import { useEffect, useState } from 'react';
import { apiRequest, formatBytes, formatTimestamp, isAbortError } from '../api/client';
import type { ComplianceControl, CompliancePosture, ObservabilitySummary, WorkspaceId } from '../api/types';
import { ErrorBanner } from '../components/ErrorBanner';
import { SparkBars } from '../components/SparkBars';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

export default function OverviewWorkspace({
  refreshToken,
  onNavigate,
}: {
  refreshToken: number;
  onNavigate: (ws: WorkspaceId) => void;
}) {
  const { identity, authEpoch } = useAuth();
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [posture, setPosture] = useState<CompliancePosture | null>(null);
  const [summaryErr, setSummaryErr] = useState<unknown>(null);
  const [postureErr, setPostureErr] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    return queryCache.onReset(() => {
      setSummary(null);
      setPosture(null);
      setSummaryErr(null);
      setPostureErr(null);
    });
  }, []);

  useEffect(() => {
    if (!identity) return;
    const expectedEpoch = queryCache.getAuthEpoch();
    const ctrl = new AbortController();
    setLoading(true);
    setSummaryErr(null);
    setPostureErr(null);

    const p1 = apiRequest<ObservabilitySummary>('/api/v1/observability/summary', { signal: ctrl.signal })
      .then((data) => {
        if (ctrl.signal.aborted) return;
        queryCache.set(identity, 'overview:summary', data, expectedEpoch);
        setSummary(data);
      })
      .catch((err) => {
        if (!isAbortError(err) && !ctrl.signal.aborted) setSummaryErr(err);
      });

    const p2 = apiRequest<CompliancePosture>('/api/v1/compliance/posture', { signal: ctrl.signal })
      .then((data) => {
        if (ctrl.signal.aborted) return;
        queryCache.set(identity, 'overview:posture', data, expectedEpoch);
        setPosture(data);
      })
      .catch((err) => {
        if (!isAbortError(err) && !ctrl.signal.aborted) setPostureErr(err);
      });

    Promise.allSettled([p1, p2]).finally(() => {
      if (!ctrl.signal.aborted) setLoading(false);
    });

    return () => ctrl.abort();
  }, [identity, authEpoch, refreshToken]);

  const controls: ComplianceControl[] = posture?.failing_controls
    ? posture.failing_controls
    : (posture?.controls || []).filter((c) => {
        const st = (c.status || '').toLowerCase();
        return st === 'fail' || st === 'failed' || st === 'critical' || st === 'warn';
      });

  const siemDropsTotal = Object.values(summary?.siem?.drop_counters || {}).reduce(
    (acc, val) => acc + (Number(val) || 0),
    0,
  );

  const taskBars = Object.entries(summary?.worker?.task_queue || {}).map(([status, count]) => ({
    label: status,
    value: Number(count) || 0,
    tone:
      status === 'failed'
        ? ('fail' as const)
        : status === 'pending'
          ? ('warn' as const)
          : status === 'completed'
            ? ('ok' as const)
            : ('default' as const),
  }));

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Overview</h1>
          <p className="workspace-subtitle">
            Executive health, corpus counters, write-journal status, and live compliance posture for tenant{' '}
            <span className="mono">{identity?.tenant_id}</span>.
          </p>
        </div>
        <div className="inline-row">
          <button type="button" className="btn" onClick={() => onNavigate('memories')}>
            Explore Memories
          </button>
          <button type="button" className="btn" onClick={() => onNavigate('audit')}>
            View Audit Log
          </button>
          <button type="button" className="btn btn-primary" onClick={() => onNavigate('compliance')}>
            Compliance Hub
          </button>
        </div>
      </div>

      {summaryErr ? <ErrorBanner error={summaryErr} principalId={identity?.principal_id} /> : null}
      {postureErr ? <ErrorBanner error={postureErr} principalId={identity?.principal_id} /> : null}

      <section aria-label="Key operational indicators" className="kpi-grid">
        <div className="kpi-item">
          <span className="kpi-label">Active Memories</span>
          <span className="kpi-value">{loading && !summary ? '—' : summary?.corpus?.memories_active ?? 0}</span>
          <span className="kpi-detail mono">
            {summary?.corpus?.memories_deleted ?? 0} soft-deleted
          </span>
        </div>
        <div className="kpi-item">
          <span className="kpi-label">Knowledge Records</span>
          <span className="kpi-value">
            {loading && !summary
              ? '—'
              : (summary?.corpus?.kg_facts ?? 0) + (summary?.corpus?.kg_entities ?? 0)}
          </span>
          <span className="kpi-detail mono">
            {summary?.corpus?.kg_facts ?? 0} facts · {summary?.corpus?.kg_entities ?? 0} entities ·{' '}
            {summary?.corpus?.beliefs ?? 0} beliefs
          </span>
        </div>
        <div className="kpi-item">
          <span className="kpi-label">Audit Errors (24h)</span>
          <span className="kpi-value">{loading && !summary ? '—' : summary?.errors_24h ?? 0}</span>
          <span className="kpi-detail">
            {siemDropsTotal > 0 ? `${siemDropsTotal} SIEM drops` : 'Zero SIEM drops'}
          </span>
        </div>
        <div className="kpi-item">
          <span className="kpi-label">Write Journal</span>
          <span className="kpi-value">
            {summary ? (summary.journal.enabled ? 'Enabled' : 'Direct') : '—'}
          </span>
          <span className="kpi-detail mono">
            DB size: {formatBytes(summary?.db_size_bytes)}
          </span>
        </div>
        <div className="kpi-item">
          <span className="kpi-label">Config Drift</span>
          <span className="kpi-value">
            {summary?.drift?.available ? `${summary.drift.critical_count} crit` : '—'}
          </span>
          <span className="kpi-detail mono">
            {summary?.drift?.total_flags ?? 0} total flags
          </span>
        </div>
        <div className="kpi-item">
          <span className="kpi-label">Compliance Posture</span>
          <span className="kpi-value">
            {posture?.overall_status ? posture.overall_status : posture?.score !== undefined ? `${posture.score}%` : '—'}
          </span>
          <span className="kpi-detail">
            {`${controls.length} controls requiring attention`}
          </span>
        </div>
      </section>

      <div className="split-grid">
        <section className="panel" aria-label="Failing or warning compliance controls">
          <div className="panel-header">
            <h2 className="panel-title">Controls Requiring Attention</h2>
            <button type="button" className="btn btn-sm" onClick={() => onNavigate('compliance')}>
              Open Compliance
            </button>
          </div>
          {controls.length === 0 ? (
            <div className="banner banner-ok">
              <span>{posture ? 'No failing controls reported.' : 'Load Compliance posture to inspect controls.'}</span>
            </div>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Control</th>
                    <th>Status</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>
                  {controls.slice(0, 8).map((c, idx) => (
                    <tr key={`${c.id || c.name || idx}`}>
                      <td className="mono">{c.name || c.control || c.id || 'control'}</td>
                      <td>
                        <StatusBadge label={c.status || 'warn'} />
                      </td>
                      <td>{c.detail || c.message || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="panel" aria-label="Worker queue and backups">
          <div className="panel-header">
            <h2 className="panel-title">Worker Queue & Backups</h2>
            <button type="button" className="btn btn-sm" onClick={() => onNavigate('operations')}>
              Open Operations
            </button>
          </div>
          {taskBars.length > 0 ? (
            <SparkBars data={taskBars} ariaLabel="Task queue counts by status" />
          ) : (
            <p className="workspace-subtitle">
              Task queue breakdown is visible to global admins when background tasks exist.
            </p>
          )}
          {summary?.backups && (
            <dl className="kv-list">
              <dt>Stored Backups</dt>
              <dd className="mono">{summary.backups.count}</dd>
              <dt>Latest Backup</dt>
              <dd className="mono">{formatTimestamp(summary.backups.last_backup_ts)}</dd>
            </dl>
          )}
        </section>
      </div>
    </>
  );
}
