import { useEffect, useState } from 'react';
import { apiRequest, formatBytes, formatTimestamp, isAbortError } from '../api/client';
import type { BackupRow, JobRow, ObservabilitySummary, PaginatedResponse } from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { ErrorBanner } from '../components/ErrorBanner';
import { SparkBars } from '../components/SparkBars';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type OpsTab = 'metrics' | 'jobs' | 'backups' | 'coordination';
type CoordTab = 'agents' | 'locks' | 'tasks' | 'messages' | 'audit';

export default function OperationsWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<OpsTab>('metrics');
  const [coordTab, setCoordTab] = useState<CoordTab>('agents');
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [jobs, setJobs] = useState<JobRow[]>([]);
  const [backups, setBackups] = useState<BackupRow[]>([]);
  const [coordRows, setCoordRows] = useState<Array<Record<string, unknown>>>([]);
  const [restoreTarget, setRestoreTarget] = useState<BackupRow | null>(null);
  const [restoring, setRestoring] = useState(false);
  const [reclaimOpen, setReclaimOpen] = useState(false);
  const [reclaiming, setReclaiming] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [localRefresh, setLocalRefresh] = useState(0);

  useEffect(() => {
    return queryCache.onReset(() => {
      setSummary(null);
      setJobs([]);
      setBackups([]);
      setCoordRows([]);
      setRestoreTarget(null);
      setReclaimOpen(false);
      setError(null);
    });
  }, []);

  useEffect(() => {
    if (!identity) return;
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);

    if (tab === 'metrics') {
      apiRequest<ObservabilitySummary>('/api/v1/observability/summary', { signal: ctrl.signal })
        .then((res) => { if (!ctrl.signal.aborted) setSummary(res); })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'jobs') {
      // Single batched request for all scheduled/queued jobs.
      apiRequest<PaginatedResponse<JobRow>>('/api/v1/operations/jobs?limit=250', { signal: ctrl.signal })
        .then((res) => { if (!ctrl.signal.aborted) setJobs(res.items || []); })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'backups') {
      apiRequest<PaginatedResponse<BackupRow>>('/api/v1/operations/backups?limit=100', { signal: ctrl.signal })
        .then((res) => { if (!ctrl.signal.aborted) setBackups(res.items || []); })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'coordination') {
      apiRequest<PaginatedResponse<Record<string, unknown>>>(`/api/v1/coordination/${coordTab}?limit=100`, {
        signal: ctrl.signal,
      })
        .then((res) => { if (!ctrl.signal.aborted) setCoordRows(res.items || []); })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    }

    return () => ctrl.abort();
  }, [tab, coordTab, identity, authEpoch, refreshToken, localRefresh]);

  const handleEnqueue = async (jobName: string) => {
    setError(null);
    try {
      await apiRequest(`/api/v1/operations/jobs/${encodeURIComponent(jobName)}/enqueue`, {
        method: 'POST',
        body: {},
      });
      setNotice(`Enqueued job "${jobName}".`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    }
  };

  const handleCreateBackup = async () => {
    setError(null);
    try {
      await apiRequest('/api/v1/operations/backups', { method: 'POST', body: { label: 'operator' } });
      setNotice('Encrypted backup created.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    }
  };

  const handleValidateBackup = async (id: string) => {
    setError(null);
    try {
      const res = await apiRequest<{ valid?: boolean }>(`/api/v1/operations/backups/${encodeURIComponent(id)}/validate`, {
        method: 'POST',
        body: {},
      });
      setNotice(res.valid ? `Backup ${id} passed validation.` : `Backup ${id} failed validation.`);
    } catch (err) {
      setError(err);
    }
  };

  const handleRestoreConfirm = async () => {
    if (!restoreTarget) return;
    setRestoring(true);
    setError(null);
    try {
      await apiRequest(`/api/v1/operations/backups/${encodeURIComponent(restoreTarget.id)}/restore`, {
        method: 'POST',
        body: { confirm: true, confirm_id: restoreTarget.id },
      });
      setRestoreTarget(null);
      setNotice('Backup restored with pre-restore snapshot and GDPR tombstone replay.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setRestoring(false);
    }
  };

  const handleReclaimConfirm = async () => {
    setReclaiming(true);
    setError(null);
    try {
      const res = await apiRequest<{ reclaimed?: number }>('/api/v1/coordination/tasks/reclaim', {
        method: 'POST',
        body: { stale_seconds: 300 },
      });
      setReclaimOpen(false);
      setNotice(`Reclaimed ${res.reclaimed ?? 0} stale tasks.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setReclaiming(false);
    }
  };

  const siemBars = Object.entries(summary?.siem?.drop_counters || {}).map(([k, v]) => ({
    label: k,
    value: Number(v) || 0,
    tone: Number(v) > 0 ? ('fail' as const) : ('ok' as const),
  }));

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Operations</h1>
          <p className="workspace-subtitle">
            Monitor live SLIs, enqueue scheduled jobs in one batched view, manage encrypted backups, and inspect multi-agent coordination.
          </p>
        </div>
      </div>

      <div className="subtabs" role="tablist" aria-label="Operations views">
        <button type="button" role="tab" aria-selected={tab === 'metrics'} className="subtab" onClick={() => setTab('metrics')}>Live Metrics & SLIs</button>
        <button type="button" role="tab" aria-selected={tab === 'jobs'} className="subtab" onClick={() => setTab('jobs')}>Jobs & Queue</button>
        <button type="button" role="tab" aria-selected={tab === 'backups'} className="subtab" onClick={() => setTab('backups')}>Backups & Restore</button>
        <button type="button" role="tab" aria-selected={tab === 'coordination'} className="subtab" onClick={() => setTab('coordination')}>Coordination</button>
      </div>

      {error ? <ErrorBanner error={error} principalId={identity?.principal_id} /> : null}
      {notice && (
        <div className="banner banner-ok" role="status">
          <span>{notice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      {tab === 'metrics' && (
        <div className="explorer">
          <div className="kpi-grid">
            <div className="kpi-item">
              <span className="kpi-label">Active Memories</span>
              <span className="kpi-value">{summary?.corpus?.memories_active ?? '—'}</span>
            </div>
            <div className="kpi-item">
              <span className="kpi-label">DB Footprint</span>
              <span className="kpi-value">{formatBytes(summary?.db_size_bytes)}</span>
            </div>
            <div className="kpi-item">
              <span className="kpi-label">Errors (24h)</span>
              <span className="kpi-value">{summary?.errors_24h ?? '—'}</span>
            </div>
            <div className="kpi-item">
              <span className="kpi-label">Drift Flags</span>
              <span className="kpi-value">{summary?.drift?.total_flags ?? '—'}</span>
            </div>
          </div>
          <section className="panel">
            <h2 className="panel-title">SIEM Drop Counters</h2>
            {siemBars.length > 0 ? (
              <SparkBars data={siemBars} ariaLabel="SIEM drop counters by target" />
            ) : (
              <p className="workspace-subtitle">{loading ? 'Loading metrics…' : 'Zero SIEM drop counters reported.'}</p>
            )}
          </section>
        </div>
      )}

      {tab === 'jobs' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Jobs & Queue ({jobs.length})</h2>
          </div>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr><th>Job</th><th>Freq</th><th>Status</th><th>Runs</th><th>Errors</th><th>Pending</th><th>Last Run</th><th>Action</th></tr>
              </thead>
              <tbody>
                {jobs.length === 0 && (
                  <tr><td colSpan={8} className="workspace-subtitle">{loading ? 'Loading jobs…' : 'No scheduled jobs returned.'}</td></tr>
                )}
                {jobs.map((j) => (
                  <tr key={j.name}>
                    <td className="mono">{j.name}</td>
                    <td className="mono">{j.freq}</td>
                    <td><StatusBadge label={j.last_status} /></td>
                    <td className="mono">{j.run_count}</td>
                    <td className="mono">{j.error_count}</td>
                    <td className="mono">{j.pending_count}</td>
                    <td className="mono">{formatTimestamp(j.last_run_at)}</td>
                    <td>
                      <button type="button" className="btn btn-sm" onClick={() => void handleEnqueue(j.name)}>
                        Run Now
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {tab === 'backups' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Encrypted Backups ({backups.length})</h2>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => void handleCreateBackup()}>
              Create Backup
            </button>
          </div>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr><th>Backup ID</th><th>Size</th><th>Encrypted</th><th>Validation</th><th>Created</th><th>Actions</th></tr>
              </thead>
              <tbody>
                {backups.length === 0 && (
                  <tr><td colSpan={6} className="workspace-subtitle">{loading ? 'Loading backups…' : 'No backups found.'}</td></tr>
                )}
                {backups.map((b) => (
                  <tr key={b.id}>
                    <td className="mono">{b.id}</td>
                    <td className="mono">{formatBytes(b.size_bytes)}</td>
                    <td><StatusBadge label={b.encrypted ? 'Encrypted' : 'Plaintext'} tone={b.encrypted ? 'ok' : 'warn'} /></td>
                    <td><StatusBadge label={b.validation_status} /></td>
                    <td className="mono">{formatTimestamp(b.created_at)}</td>
                    <td>
                      <div className="inline-row">
                        <button type="button" className="btn btn-sm" onClick={() => void handleValidateBackup(b.id)}>
                          Validate
                        </button>
                        <button type="button" className="btn btn-danger btn-sm" onClick={() => setRestoreTarget(b)}>
                          Restore
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {tab === 'coordination' && (
        <section className="panel">
          <div className="panel-header">
            <div className="subtabs" role="tablist" aria-label="Coordination tables">
              {(['agents', 'locks', 'tasks', 'messages', 'audit'] as CoordTab[]).map((sub) => (
                <button
                  key={sub}
                  type="button"
                  role="tab"
                  aria-selected={coordTab === sub}
                  className="subtab"
                  onClick={() => setCoordTab(sub)}
                >
                  {sub}
                </button>
              ))}
            </div>
            {coordTab === 'tasks' && (
              <button type="button" className="btn btn-danger btn-sm" onClick={() => setReclaimOpen(true)}>
                Bulk Reclaim Stale
              </button>
            )}
          </div>
          {loading ? (
            <p className="workspace-subtitle">Loading {coordTab}…</p>
          ) : coordRows.length === 0 ? (
            <p className="workspace-subtitle">No records in {coordTab}.</p>
          ) : (
            <pre className="code-block">{JSON.stringify(coordRows, null, 2)}</pre>
          )}
        </section>
      )}

      <ConfirmModal
        open={Boolean(restoreTarget)}
        targetId={restoreTarget?.id || ''}
        tenantId={identity?.tenant_id || ''}
        action="restore_backup"
        title="Restore Database Backup"
        description="Creates a pre-restore snapshot, restores the selected backup, and replays GDPR erasure tombstones."
        confirmPhrase={restoreTarget ? `RESTORE ${restoreTarget.id}` : ''}
        confirmLabel="Restore Backup"
        busy={restoring}
        onConfirm={handleRestoreConfirm}
        onClose={() => setRestoreTarget(null)}
      />

      <ConfirmModal
        open={reclaimOpen}
        targetId="shared_tasks:stale"
        tenantId={identity?.tenant_id || ''}
        action="reclaim_stale_tasks"
        title="Bulk Reclaim Stale Tasks"
        description="Resets tasks inactive for more than 300 seconds back to pending."
        confirmPhrase="RECLAIM STALE"
        confirmLabel="Reclaim Tasks"
        busy={reclaiming}
        onConfirm={handleReclaimConfirm}
        onClose={() => setReclaimOpen(false)}
      />
    </>
  );
}
