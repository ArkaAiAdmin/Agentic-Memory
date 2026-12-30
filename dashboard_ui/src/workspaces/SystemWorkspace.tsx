import { useEffect, useState } from 'react';
import { apiDownload, apiRequest, isAbortError } from '../api/client';
import type { CloudDeploymentsResponse, ConfigResponse } from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { ErrorBanner } from '../components/ErrorBanner';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type SystemTab = 'config' | 'exports' | 'billing';

export default function SystemWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<SystemTab>('config');
  const [configData, setConfigData] = useState<ConfigResponse | null>(null);
  const [cloudActive, setCloudActive] = useState<boolean>(false);
  const [cloudDeployments, setCloudDeployments] = useState<CloudDeploymentsResponse | null>(null);
  const [flagKey, setFlagKey] = useState('');
  const [flagValue, setFlagValue] = useState('');
  const [patchTarget, setPatchTarget] = useState<{ key: string; value: string } | null>(null);
  const [patching, setPatching] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [localRefresh, setLocalRefresh] = useState(0);

  useEffect(() => {
    return queryCache.onReset(() => {
      setConfigData(null);
      setCloudActive(false);
      setCloudDeployments(null);
      setPatchTarget(null);
      setError(null);
    });
  }, []);

  // Probe cloud deployments strictly to determine whether Billing & Quotas tab applies.
  useEffect(() => {
    if (!identity) return;
    const ctrl = new AbortController();
    apiRequest<CloudDeploymentsResponse>('/api/v1/cloud/deployments', {
      signal: ctrl.signal,
      skipUnauthorizedRedirect: true,
    })
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const rows = res.deployments || res.items || [];
        const active = Boolean(res.active || res.configured || rows.length > 0);
        setCloudActive(active);
        setCloudDeployments(active ? res : null);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) {
          setCloudActive(false);
          setCloudDeployments(null);
        }
      });
    return () => ctrl.abort();
  }, [identity, authEpoch, refreshToken]);

  useEffect(() => {
    if (!identity || tab !== 'config') return;
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);
    apiRequest<ConfigResponse>('/api/v1/config', { signal: ctrl.signal })
      .then((res) => { if (!ctrl.signal.aborted) setConfigData(res); })
      .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [identity, authEpoch, tab, refreshToken, localRefresh]);

  const handlePatchConfirm = async () => {
    if (!patchTarget) return;
    setPatching(true);
    setError(null);
    try {
      await apiRequest('/api/v1/config/flags', {
        method: 'PATCH',
        body: { flags: { [patchTarget.key]: patchTarget.value } },
      });
      setPatchTarget(null);
      setFlagKey('');
      setFlagValue('');
      setNotice(`Patched flag ${patchTarget.key}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setPatching(false);
    }
  };

  const handleDownload = async (endpoint: string, filename: string) => {
    setError(null);
    try {
      await apiDownload(endpoint, filename);
      setNotice(`Downloaded ${filename}.`);
    } catch (err) {
      setError(err);
    }
  };

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">System</h1>
          <p className="workspace-subtitle">
            Inspect redacted runtime configuration, patch allowlisted flags with audit trails, and run RBAC-gated data exports.
          </p>
        </div>
      </div>

      <div className="subtabs" role="tablist" aria-label="System views">
        <button type="button" role="tab" aria-selected={tab === 'config'} className="subtab" onClick={() => setTab('config')}>
          Configuration
        </button>
        <button type="button" role="tab" aria-selected={tab === 'exports'} className="subtab" onClick={() => setTab('exports')}>
          Data Exports
        </button>
        {cloudActive && (
          <button type="button" role="tab" aria-selected={tab === 'billing'} className="subtab" onClick={() => setTab('billing')}>
            Billing & Quotas
          </button>
        )}
      </div>

      {error ? <ErrorBanner error={error} principalId={identity?.principal_id} /> : null}
      {notice && (
        <div className="banner banner-ok" role="status">
          <span>{notice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      {tab === 'config' && (
        <div className="explorer">
          <section className="panel">
            <h2 className="panel-title">Patch Feature Flag</h2>
            <form
              className="inline-row"
              onSubmit={(e) => {
                e.preventDefault();
                if (!flagKey.trim()) return;
                setPatchTarget({ key: flagKey.trim(), value: flagValue });
              }}
            >
              <input
                className="input mono"
                placeholder="MEMORY_FLAG_NAME"
                aria-label="Flag name"
                value={flagKey}
                onChange={(e) => setFlagKey(e.target.value)}
              />
              <input
                className="input mono"
                placeholder="value"
                aria-label="Flag value"
                value={flagValue}
                onChange={(e) => setFlagValue(e.target.value)}
              />
              <button type="submit" className="btn btn-primary btn-sm">Review Patch</button>
            </form>
          </section>

          <section className="panel">
            <h2 className="panel-title">Redacted Configuration</h2>
            <pre className="code-block">
              {loading ? 'Loading configuration…' : JSON.stringify(configData, null, 2)}
            </pre>
          </section>
        </div>
      )}

      {tab === 'exports' && (
        <section className="panel">
          <h2 className="panel-title">RBAC-Gated Data Exports</h2>
          <p className="workspace-subtitle">
            Each export enforces server-side RBAC permissions and row caps.
          </p>
          <div className="inline-row">
            <button type="button" className="btn" onClick={() => void handleDownload('/api/v1/memories?format=json', 'memories.json')}>
              Memories (JSON)
            </button>
            <button type="button" className="btn" onClick={() => void handleDownload('/api/v1/memories?format=csv', 'memories.csv')}>
              Memories (CSV)
            </button>
            <button type="button" className="btn" onClick={() => void handleDownload('/api/v1/audit/logs?format=json', 'audit-logs.json')}>
              Audit Logs (JSON)
            </button>
            <button type="button" className="btn" onClick={() => void handleDownload('/api/v1/audit/logs?format=csv', 'audit-logs.csv')}>
              Audit Logs (CSV)
            </button>
          </div>
        </section>
      )}

      {tab === 'billing' && cloudActive && (
        <section className="panel">
          <h2 className="panel-title">Billing & Quotas</h2>
          <pre className="code-block">{JSON.stringify(cloudDeployments, null, 2)}</pre>
        </section>
      )}

      <ConfirmModal
        open={Boolean(patchTarget)}
        targetId={patchTarget?.key || ''}
        tenantId={identity?.tenant_id || ''}
        action="patch_config_flag"
        title="Patch Runtime Configuration Flag"
        description="Updates the selected configuration flag via an audited atomic write."
        confirmPhrase={patchTarget ? `PATCH ${patchTarget.key}` : ''}
        confirmLabel="Apply Flag Patch"
        busy={patching}
        onConfirm={handlePatchConfirm}
        onClose={() => setPatchTarget(null)}
      />
    </>
  );
}
