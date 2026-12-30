import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import App from '../src/App';
import { queryCache } from '../src/state/cache';

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('AuthGate fail-closed session flow', () => {
  it('renders Sign In with zero data when /auth/me returns 401, handles invalid login, then signs in and out cleanly', async () => {
    const user = userEvent.setup();
    let loggedIn = false;

    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes('/api/v1/auth/me')) {
        return loggedIn
          ? jsonRes({
              principal_id: 'op@acme',
              tenant_id: 'acme',
              roles: ['admin'],
              is_global_admin: false,
              csrf_token: 'csrf-login',
            })
          : jsonRes({ error: { code: 'UNAUTHORIZED', message: 'Authentication required' } }, 401);
      }
      if (url.includes('/api/v1/auth/login')) {
        const body = JSON.parse(String(init?.body || '{}')) as { token?: string };
        if (body.token === 'valid-tok') {
          loggedIn = true;
          return jsonRes({
            status: 'ok',
            principal_id: 'op@acme',
            tenant_id: 'acme',
            roles: ['admin'],
            is_global_admin: false,
            csrf_token: 'csrf-login',
          });
        }
        return jsonRes({ error: 'Invalid token' }, 401);
      }
      if (url.includes('/api/v1/auth/logout')) {
        loggedIn = false;
        return jsonRes({ status: 'ok' });
      }
      if (url.includes('/readyz')) return jsonRes({ status: 'alive' });
      if (url.includes('/api/v1/observability/summary')) {
        return jsonRes({
          corpus: { memories_active: 9, memories_deleted: 0, kg_facts: 0, kg_entities: 0, beliefs: 0 },
          journal: { enabled: true },
          worker: { task_queue: null },
          siem: { drop_counters: {} },
          backups: null,
          db_size_bytes: 100,
          drift: { available: false, critical_count: 0, total_flags: 0 },
          errors_24h: 0,
        });
      }
      if (url.includes('/api/v1/compliance/posture')) return jsonRes({ overall_status: 'healthy', controls: [] });
      return jsonRes({});
    });

    render(<App />);
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Sign in to Operator Console' })).toBeInTheDocument());
    expect(screen.queryByTestId('active-tenant-pill')).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent('Active Memories');

    await user.type(screen.getByLabelText('API / Principal Token'), 'bad-tok');
    await user.click(screen.getByRole('button', { name: 'Sign In' }));
    await waitFor(() => expect(screen.getByText('Invalid or expired API token.')).toBeInTheDocument());

    await user.clear(screen.getByLabelText('API / Principal Token'));
    await user.type(screen.getByLabelText('API / Principal Token'), 'valid-tok');
    await user.click(screen.getByRole('button', { name: 'Sign In' }));
    await waitFor(() => expect(screen.getByTestId('active-tenant-pill')).toHaveTextContent('acme'));
    expect(window.localStorage.length).toBe(1); // only am_theme
    expect(window.localStorage.getItem('am_theme')).not.toBeNull();

    await user.click(screen.getByRole('button', { name: 'Sign out' }));
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Sign in to Operator Console' })).toBeInTheDocument());
    expect(queryCache.size()).toBe(0);
    expect(fetchSpy.mock.calls.some(([u]) => String(u).includes('/api/v1/auth/logout'))).toBe(true);
  });
});
