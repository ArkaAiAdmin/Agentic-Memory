import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from '../src/App';
import { apiRequest, getActiveTenantOverride, parseApiErrorPayload, safeExternalUrl, setActiveTenantOverride, setCsrfToken } from '../src/api/client';
import { ConfirmModal } from '../src/components/ConfirmModal';
import { ErrorBanner } from '../src/components/ErrorBanner';
import { AuthGate } from '../src/state/auth';
import { queryCache } from '../src/state/cache';
import AuditWorkspace from '../src/workspaces/AuditWorkspace';
import ComplianceWorkspace from '../src/workspaces/ComplianceWorkspace';
import KnowledgeWorkspace from '../src/workspaces/KnowledgeWorkspace';
import MemoriesWorkspace from '../src/workspaces/MemoriesWorkspace';

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function collectFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const st = statSync(full);
    if (st.isDirectory()) out.push(...collectFiles(full));
    else out.push(full);
  }
  return out;
}

describe('Security vectors & state isolation', () => {
  it('Vector 7: renders XSS payloads in memory, KG label, and audit error strictly as inert text', async () => {
    const xssPayload = '<img src=x onerror="window.__xss_fired=1">';
    const jsUrlPayload = 'javascript:alert(1)';
    (window as unknown as Record<string, unknown>).__xss_fired = undefined;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'op@acme',
          tenant_id: 'tenant-a',
          roles: ['admin'],
          is_global_admin: true,
          csrf_token: 'csrf-123',
        });
      }
      if (url.includes('/api/v1/memories')) {
        return jsonRes({
          items: [{ id: 'm-xss', content: `${xssPayload} ${jsUrlPayload}`, category: 'decisions', tier: 'hot', importance: 3 }],
          total: 1,
          limit: 50,
          offset: 0,
        });
      }
      if (url.includes('/api/v1/kg/nodes')) {
        return jsonRes({ nodes: [{ id: 'n-1', name: xssPayload, type: 'concept', facts: [], properties: {} }] });
      }
      if (url.includes('/api/v1/kg/edges')) {
        return jsonRes({ edges: [] });
      }
      if (url.includes('/api/v1/audit/logs')) {
        return jsonRes({
          items: [{ id: 1, tool: 'memory_save', status: 'error', error: `${xssPayload} ${jsUrlPayload}`, principal_id: 'op@acme' }],
          total: 1,
          limit: 50,
          offset: 0,
        });
      }
      return jsonRes({ status: 'ok' });
    });

    const { unmount: u1 } = render(
      <AuthGate>
        <MemoriesWorkspace refreshToken={0} />
      </AuthGate>,
    );
    await waitFor(() => expect(screen.getByText(new RegExp('<img src=x'))).toBeInTheDocument());
    expect(document.querySelectorAll('img')).toHaveLength(0);
    expect((window as unknown as Record<string, unknown>).__xss_fired).toBeUndefined();
    u1();

    const { unmount: u2 } = render(
      <AuthGate>
        <KnowledgeWorkspace refreshToken={0} />
      </AuthGate>,
    );
    await waitFor(() => expect(screen.getByText(xssPayload)).toBeInTheDocument());
    expect(document.querySelectorAll('img')).toHaveLength(0);
    expect((window as unknown as Record<string, unknown>).__xss_fired).toBeUndefined();
    u2();

    render(
      <AuthGate>
        <AuditWorkspace refreshToken={0} />
      </AuthGate>,
    );
    await waitFor(() => expect(screen.getByText(new RegExp('<img src=x'))).toBeInTheDocument());
    expect(document.querySelectorAll('img')).toHaveLength(0);
    expect((window as unknown as Record<string, unknown>).__xss_fired).toBeUndefined();

    expect(safeExternalUrl(jsUrlPayload)).toBeNull();
    expect(safeExternalUrl('data:text/html,<script>alert(1)</script>')).toBeNull();
    expect(safeExternalUrl('https://example.com/audit')).toBe('https://example.com/audit');
  });

  it('Vector 8: switching tenants sends X-Tenant-ID on reads/mutations, aborts in-flight, purges cache, and clears on logout', async () => {
    const user = userEvent.setup();
    let abortedTenantA = false;
    const seenTenantHeaders: Array<{ url: string; method: string; tenant: string | null }> = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || 'GET').toUpperCase();
      const hdrs = new Headers(init?.headers);
      const reqTenant = hdrs.get('X-Tenant-ID');
      seenTenantHeaders.push({ url, method, tenant: reqTenant });

      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({
          principal_id: 'admin@global',
          tenant_id: 'tenant-a',
          roles: ['admin'],
          is_global_admin: true,
          csrf_token: 'csrf-t',
        });
      }
      if (url.includes('/api/v1/auth/logout')) {
        return jsonRes({ status: 'ok' });
      }
      if (url.includes('/readyz')) {
        return jsonRes({ status: 'alive' });
      }
      if (url.includes('/api/v1/observability/summary')) {
        return jsonRes({
          corpus: { memories_active: reqTenant === 'tenant-b' ? 7 : 42, memories_deleted: 0, kg_facts: 0, kg_entities: 0, beliefs: 0 },
          journal: { enabled: true },
          worker: { task_queue: null },
          siem: { drop_counters: {} },
          backups: null,
          db_size_bytes: 1024,
          drift: { available: false, critical_count: 0, total_flags: 0 },
          errors_24h: 0,
        });
      }
      if (url.includes('/api/v1/compliance/posture')) {
        return jsonRes({ overall_status: 'healthy', controls: [] });
      }
      if (url.includes('/api/v1/memories') && method === 'POST') {
        return jsonRes({ id: 'mem-beta-new', status: 'ok' }, 201);
      }
      if (url.includes('/api/v1/memories')) {
        if (reqTenant === 'tenant-b') {
          return jsonRes({
            items: [{ id: 'mem-beta-1', content: 'Beta secret row', category: 'decisions', tier: 'hot', importance: 4 }],
            total: 1,
            limit: 50,
            offset: 0,
          });
        }
        if (url.includes('offset=0') && init?.signal) {
          init.signal.addEventListener('abort', () => {
            abortedTenantA = true;
          });
        }
        return jsonRes({
          items: [{ id: 'mem-alpha-1', content: 'Alpha tenant-only row', category: 'decisions', tier: 'hot', importance: 5 }],
          total: 1,
          limit: 50,
          offset: 0,
        });
      }
      return jsonRes({ status: 'ok' });
    });

    setActiveTenantOverride(null);
    render(<App />);
    await waitFor(() => expect(screen.getByTestId('active-tenant-pill')).toHaveTextContent('tenant-a'));

    await user.click(screen.getByRole('button', { name: /Memories/ }));
    await waitFor(() => expect(screen.getByText('Alpha tenant-only row')).toBeInTheDocument());
    expect(queryCache.size()).toBeGreaterThan(0);

    const pendingCtrl = new AbortController();
    pendingCtrl.signal.addEventListener('abort', () => {
      abortedTenantA = true;
    });
    queryCache.trackController(pendingCtrl);

    const tenantInput = screen.getByLabelText('Switch active tenant');
    await user.type(tenantInput, 'tenant-b');
    await user.click(screen.getByRole('button', { name: 'Switch' }));

    await waitFor(() => expect(screen.getByTestId('active-tenant-pill')).toHaveTextContent('tenant-b'));
    await waitFor(() => expect(screen.getByText('Beta secret row')).toBeInTheDocument());
    expect(abortedTenantA).toBe(true);
    expect(screen.queryByText('Alpha tenant-only row')).not.toBeInTheDocument();

    // Verify outgoing X-Tenant-ID on read
    expect(seenTenantHeaders.some((r) => r.method === 'GET' && r.url.includes('/api/v1/memories') && r.tenant === 'tenant-b')).toBe(true);

    // Verify outgoing X-Tenant-ID on mutation
    await apiRequest('/api/v1/memories', { method: 'POST', body: { content: 'beta write' } });
    expect(seenTenantHeaders.some((r) => r.method === 'POST' && r.url.includes('/api/v1/memories') && r.tenant === 'tenant-b')).toBe(true);

    // Sign out clears X-Tenant-ID override
    await user.click(screen.getByRole('button', { name: /Sign out/i }));
    await waitFor(() => expect(getActiveTenantOverride()).toBeNull());
    seenTenantHeaders.length = 0;
    await apiRequest('/api/v1/auth/me', { skipUnauthorizedRedirect: true });
    expect(seenTenantHeaders[0].tenant).toBeNull();
  });

  it('Vector 9: ConfirmModal resets typed phrase and checkbox on target swap and reopen', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onClose = vi.fn();

    const { rerender } = render(
      <ConfirmModal
        open={true}
        targetId="mem-1"
        tenantId="tenant-a"
        action="delete"
        title="Delete Memory"
        description="Confirm destructive delete."
        confirmPhrase="DELETE mem-1"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    const input = screen.getByPlaceholderText('DELETE mem-1');
    const checkbox = screen.getByRole('checkbox');
    const submitBtn = screen.getByRole('button', { name: 'Confirm Action' });

    expect(submitBtn).toBeDisabled();
    await user.type(input, 'DELETE mem-1');
    await user.click(checkbox);
    expect(submitBtn).toBeEnabled();

    // Target swap from mem-1 -> mem-2 must immediately clear & disable submit.
    rerender(
      <ConfirmModal
        open={true}
        targetId="mem-2"
        tenantId="tenant-a"
        action="delete"
        title="Delete Memory"
        description="Confirm destructive delete."
        confirmPhrase="DELETE mem-2"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    expect(screen.getByPlaceholderText('DELETE mem-2')).toHaveValue('');
    expect(screen.getByRole('checkbox')).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Confirm Action' })).toBeDisabled();

    // Reopen reset check.
    rerender(
      <ConfirmModal
        open={false}
        targetId="mem-2"
        tenantId="tenant-a"
        action="delete"
        title="Delete Memory"
        description="Confirm destructive delete."
        confirmPhrase="DELETE mem-2"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );
    rerender(
      <ConfirmModal
        open={true}
        targetId="mem-2"
        tenantId="tenant-a"
        action="delete"
        title="Delete Memory"
        description="Confirm destructive delete."
        confirmPhrase="DELETE mem-2"
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );
    expect(screen.getByPlaceholderText('DELETE mem-2')).toHaveValue('');
    expect(screen.getByRole('checkbox')).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Confirm Action' })).toBeDisabled();
  });

  it('attaches X-CSRF-Token and credentials same-origin on mutations', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonRes({ status: 'ok' }));
    setCsrfToken('mem-csrf-token');

    await apiRequest('/api/v1/memories', { method: 'POST', body: { content: 'hi' } });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const init = fetchSpy.mock.calls[0][1] as RequestInit;
    expect(init.credentials).toBe('same-origin');
    expect((init.headers as Headers).get('X-CSRF-Token')).toBe('mem-csrf-token');

    document.cookie = 'am_csrf=cookie-csrf-token; path=/';
    await apiRequest('/api/v1/memories/m1', { method: 'PATCH', body: { tier: 'cold' } });
    const init2 = fetchSpy.mock.calls[1][1] as RequestInit;
    expect((init2.headers as Headers).get('X-CSRF-Token')).toBe('cookie-csrf-token');
  });

  it('parses both structured _cp_error and legacy string errors and renders 403 banner', () => {
    const structured = parseApiErrorPayload(403, {
      error: {
        code: 'FORBIDDEN',
        message: 'Forbidden: requires compliance:gdpr',
        required_permission: 'compliance:gdpr',
        request_id: 'req_123',
      },
    });
    expect(structured.status).toBe(403);
    expect(structured.requiredPermission).toBe('compliance:gdpr');
    expect(structured.requestId).toBe('req_123');

    const legacy = parseApiErrorPayload(400, { error: 'Legacy failure' });
    expect(legacy.message).toBe('Legacy failure');

    render(<ErrorBanner error={structured} principalId="reader@acme" />);
    const banner = screen.getByTestId('permission-denied-banner');
    expect(banner).toHaveTextContent('Permission Denied (403)');
    expect(banner).toHaveTextContent('compliance:gdpr');
    expect(banner).toHaveTextContent('reader@acme');
  });

  it('static source scan: zero forbidden sinks, raw query routes, hex literals in TSX, or token storage', () => {
    const srcDir = resolve(process.cwd(), 'src');
    const files = collectFiles(srcDir);
    expect(files.length).toBeGreaterThan(0);

    const forbiddenPatterns = [
      { name: 'raw-query-route', re: new RegExp('/api/v1/' + 'query') },
      { name: 'dangerous-html', re: new RegExp('dangerouslySet' + 'InnerHTML') },
      { name: 'inner-html', re: new RegExp('\\binner' + 'HTML\\b') },
      { name: 'outer-html', re: new RegExp('\\bouter' + 'HTML\\b') },
      { name: 'doc-write', re: new RegExp('document\\.' + 'write\\b') },
      { name: 'eval-call', re: new RegExp('\\beval\\s*' + '\\(') },
      { name: 'new-func', re: new RegExp('new\\s+' + 'Function\\b') },
      { name: 'token-in-storage', re: new RegExp('(localStorage|sessionStorage)\\.setItem\\([^)]*token', 'i') },
    ];

    const violations: string[] = [];
    for (const file of files) {
      const content = readFileSync(file, 'utf8');
      for (const p of forbiddenPatterns) {
        if (p.re.test(content)) {
          violations.push(`${file}: matched ${p.name}`);
        }
      }
      if (file.endsWith('.tsx')) {
        if (/#[0-9a-fA-F]{3,8}\b/.test(content)) {
          violations.push(`${file}: hardcoded hex color`);
        }
        if (/\bstyle=\{\{/.test(content)) {
          violations.push(`${file}: inline style prop`);
        }
      }
    }

    expect(violations).toEqual([]);
  });

  it('Wave 4 contracts: Memories merge, feedback helpful, and Quality staleness/near_duplicates', async () => {
    const user = userEvent.setup();
    const sentBodies: Array<{ url: string; method: string; body: unknown }> = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || 'GET').toUpperCase();
      if (init?.body && typeof init.body === 'string') {
        sentBodies.push({ url, method, body: JSON.parse(init.body) });
      }
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({ principal_id: 'op@acme', tenant_id: 'default', roles: ['admin'], is_global_admin: true, csrf_token: 'c' });
      }
      if (url.includes('/api/v1/memories/quality')) {
        return jsonRes({
          items: [],
          total: 0,
          staleness_buckets: { lt_30d: 4, d30_90: 2, gt_90d: 5 },
          near_duplicates: [{ id_a: 'm-keep', id_b: 'm-dup' }],
        });
      }
      if (url.includes('/api/v1/memories/merge') || url.includes('/feedback')) {
        return jsonRes({ ok: true });
      }
      if (url.includes('/api/v1/memories')) {
        return jsonRes({
          items: [{ id: 'm-1', content: 'Contract memory row', category: 'lessons', tier: 'hot', importance: 3 }],
          total: 1,
          limit: 50,
          offset: 0,
        });
      }
      return jsonRes({ status: 'ok' });
    });

    render(
      <AuthGate>
        <MemoriesWorkspace refreshToken={0} />
      </AuthGate>,
    );

    await waitFor(() => expect(screen.getByText('Contract memory row')).toBeInTheDocument());
    await user.click(screen.getByText('Contract memory row'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'CTR +1' })).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'CTR +1' }));
    await waitFor(() =>
      expect(sentBodies.some((r) => r.url.includes('/m-1/feedback') && (r.body as { signal?: string }).signal === 'helpful')).toBe(true),
    );
    await user.click(screen.getByRole('button', { name: 'Close detail drawer' }));

    await user.click(screen.getByRole('tab', { name: 'Quality & Cleanup' }));
    await waitFor(() => expect(screen.getByText('m-keep, m-dup')).toBeInTheDocument());
    expect(screen.getByText('7')).toBeInTheDocument(); // 2 + 5 stale candidates

    await user.click(screen.getByRole('button', { name: 'Merge' }));
    await user.type(screen.getByPlaceholderText('MERGE m-keep'), 'MERGE m-keep');
    await user.click(screen.getByRole('checkbox'));
    await user.click(screen.getByRole('button', { name: 'Merge Records' }));

    await waitFor(() =>
      expect(
        sentBodies.some((r) => {
          if (!r.url.includes('/api/v1/memories/merge')) return false;
          const b = r.body as { keep_id?: string; merge_ids?: string[]; confirm?: boolean };
          return b.keep_id === 'm-keep' && Array.isArray(b.merge_ids) && b.merge_ids[0] === 'm-dup' && b.confirm === true;
        }),
      ).toBe(true),
    );
  });

  it('Wave 4 contracts: Knowledge nodes/edges/facts/beliefs, supersede content, and retract ConfirmModal', async () => {
    const user = userEvent.setup();
    const sentBodies: Array<{ url: string; method: string; body: unknown }> = [];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      const method = String(init?.method || 'GET').toUpperCase();
      if (init?.body && typeof init.body === 'string') {
        sentBodies.push({ url, method, body: JSON.parse(init.body) });
      }
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({ principal_id: 'op@acme', tenant_id: 'default', roles: ['admin'], is_global_admin: true, csrf_token: 'c' });
      }
      if (url.includes('/api/v1/kg/nodes')) {
        return jsonRes({ nodes: [{ id: 'n-1', name: 'AlphaNode', type: 'entity' }] });
      }
      if (url.includes('/api/v1/kg/edges')) {
        return jsonRes({ edges: [{ source: 'n-1', target: 'n-2', relation: 'links_to', weight: 1.0 }] });
      }
      if (url.includes('/api/v1/kg/facts')) {
        return jsonRes({
          items: [{ id: 'f-1', subject: 'A', predicate: 'uses', object: 'B', confidence: 0.9, valid_at: '2026-01-01', invalid_at: '2026-06-01' }],
          total: 1,
        });
      }
      if (url.includes('/api/v1/beliefs/b-1/supersede') || url.includes('/api/v1/beliefs/b-1/retract')) {
        return jsonRes({ ok: true });
      }
      if (url.includes('/api/v1/beliefs')) {
        return jsonRes({ beliefs: [{ id: 'b-1', content: 'Original belief text', status: 'active', confidence: 0.8 }], count: 1 });
      }
      return jsonRes({ status: 'ok' });
    });

    render(
      <AuthGate>
        <KnowledgeWorkspace refreshToken={0} />
      </AuthGate>,
    );

    await waitFor(() => expect(screen.getByText('AlphaNode')).toBeInTheDocument());
    expect(screen.getByText('links_to')).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: 'Facts & Validity' }));
    await waitFor(() => expect(screen.getByText('2026-01-01')).toBeInTheDocument());
    expect(screen.getByText('2026-06-01')).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: 'Beliefs & Conflicts' }));
    await waitFor(() => expect(screen.getByText('Original belief text')).toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: 'Supersede' }));
    await user.type(screen.getByLabelText('Replacement Content'), 'Updated belief content');
    await user.click(screen.getByRole('button', { name: 'Confirm Supersede' }));
    await waitFor(() =>
      expect(
        sentBodies.some((r) => r.url.includes('/b-1/supersede') && (r.body as { content?: string }).content === 'Updated belief content'),
      ).toBe(true),
    );

    await user.click(screen.getByRole('button', { name: 'Retract' }));
    expect(screen.getByText('Retract Belief Assertion')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('RETRACT b-1'), 'RETRACT b-1');
    await user.click(screen.getByRole('checkbox'));
    await user.click(screen.getByRole('button', { name: 'Retract Belief' }));
    await waitFor(() => expect(sentBodies.some((r) => r.url.includes('/b-1/retract'))).toBe(true));
  });

  it('Wave 4 contracts: Compliance holds/requests/subjects, release ConfirmModal, and JSON evidence pack', async () => {
    const user = userEvent.setup();
    const sentRequests: Array<{ url: string; method: string; body: unknown }> = [];
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => 'blob:test');
    URL.revokeObjectURL = vi.fn();

    try {
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
        const url = String(input);
        const method = String(init?.method || 'GET').toUpperCase();
        sentRequests.push({
          url,
          method,
          body: init?.body && typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
        });
        if (url.includes('/api/v1/auth/me')) {
          return jsonRes({ principal_id: 'op@acme', tenant_id: 'default', roles: ['admin'], is_global_admin: true, csrf_token: 'c' });
        }
        if (url.includes('/api/v1/compliance/posture')) {
          return jsonRes({ overall_status: 'healthy', controls: [] });
        }
        if (url.includes('/api/v1/compliance/gdpr/subjects')) {
          return jsonRes({ items: [{ data_subject_sub: 'alice', memories: 12, kg_facts: 7, legal_hold_active: true }], total: 1 });
        }
        if (url.includes('/api/v1/compliance/gdpr/holds/h-1') && method === 'DELETE') {
          return jsonRes({ ok: true });
        }
        if (url.includes('/api/v1/compliance/gdpr/holds')) {
          return jsonRes({ tenant_id: 'default', holds: [{ id: 'h-1', data_subject_sub: 'alice', reason: 'litigation', status: 'active' }] });
        }
        if (url.includes('/api/v1/compliance/gdpr/requests')) {
          return jsonRes({ tenant_id: 'default', requests: [{ request_id: 'req-9', request_type: 'erase', status: 'completed' }] });
        }
        if (url.includes('/api/v1/compliance/evidence-pack')) {
          return jsonRes({ manifest: { version: 1 } });
        }
        return jsonRes({ status: 'ok' });
      });

      render(
        <AuthGate>
          <ComplianceWorkspace refreshToken={0} />
        </AuthGate>,
      );

      await waitFor(() => expect(screen.getByText('SOC 2 & Security Controls')).toBeInTheDocument());
      await user.click(screen.getByRole('tab', { name: 'GDPR Hub' }));
      await waitFor(() => expect(screen.getByText('litigation')).toBeInTheDocument());
      expect(screen.getByText('12')).toBeInTheDocument();
      expect(screen.getByText('7')).toBeInTheDocument();
      expect(screen.getByText('req-9')).toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: 'Release' }));
      expect(screen.getByText('Release GDPR Legal Hold')).toBeInTheDocument();
      await user.type(screen.getByPlaceholderText('RELEASE h-1'), 'RELEASE h-1');
      await user.click(screen.getByRole('checkbox'));
      await user.click(screen.getByRole('button', { name: 'Release Hold' }));
      await waitFor(() => expect(sentRequests.some((r) => r.method === 'DELETE' && r.url.includes('/holds/h-1'))).toBe(true));

      await user.click(screen.getByRole('tab', { name: 'Evidence Pack' }));
      await user.click(screen.getByRole('button', { name: /Download Signed Evidence Bundle/i }));
      await waitFor(() =>
        expect(
          sentRequests.some(
            (r) =>
              r.url.includes('/api/v1/compliance/evidence-pack') &&
              (r.body as { create_checkpoint?: boolean })?.create_checkpoint === true,
          ),
        ).toBe(true),
      );
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('Wave 4 contracts: Audit SIEM sinks renders healthy, drop_counters, and dead_letter_count', async () => {
    const user = userEvent.setup();

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/me')) {
        return jsonRes({ principal_id: 'op@acme', tenant_id: 'default', roles: ['admin'], is_global_admin: true, csrf_token: 'c' });
      }
      if (url.includes('/api/v1/audit/sinks')) {
        return jsonRes({
          sinks: [{ name: 'WebhookSink', healthy: true }],
          drop_counters: { db_queue: 3 },
          dead_letter_count: 5,
        });
      }
      if (url.includes('/api/v1/audit/dead-letter')) {
        return jsonRes({ items: [], total: 0 });
      }
      if (url.includes('/api/v1/audit/logs')) {
        return jsonRes({ items: [], total: 0 });
      }
      return jsonRes({ status: 'ok' });
    });

    render(
      <AuthGate>
        <AuditWorkspace refreshToken={0} />
      </AuthGate>,
    );

    await waitFor(() => expect(screen.getByRole('tab', { name: 'SIEM & Dead-Letter' })).toBeInTheDocument());
    await user.click(screen.getByRole('tab', { name: 'SIEM & Dead-Letter' }));
    await waitFor(() => expect(screen.getByText('WebhookSink')).toBeInTheDocument());
    expect(screen.getByText('healthy')).toBeInTheDocument();
    expect(screen.getByText('5')).toBeInTheDocument();
    expect(screen.getByText(/"db_queue": 3/)).toBeInTheDocument();
  });
});
