import { useEffect, useState } from 'react';
import { apiRequest, formatTimestamp, isAbortError } from '../api/client';
import type { AuditLogRow, AuditSinkRow, AuditSinksResponse, PaginatedResponse } from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { DataExplorer } from '../components/DataExplorer';
import type { ExplorerColumn, ExplorerFilterDef } from '../components/DataExplorer';
import { ErrorBanner } from '../components/ErrorBanner';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type AuditTab = 'explorer' | 'siem';

const AUDIT_FILTERS: ExplorerFilterDef[] = [
  {
    key: 'status',
    label: 'Status',
    type: 'select',
    options: [
      { value: 'ok', label: 'OK' },
      { value: 'error', label: 'Error' },
    ],
  },
  { key: 'tool', label: 'Tool', type: 'text', placeholder: 'memory_save…' },
  { key: 'principal_id', label: 'Principal', type: 'text', placeholder: 'principal…' },
  { key: 'min_latency_ms', label: 'Min Latency (ms)', type: 'number', placeholder: '10' },
];

export default function AuditWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<AuditTab>('explorer');
  const [chainResult, setChainResult] = useState<Record<string, unknown> | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [sinks, setSinks] = useState<AuditSinkRow[]>([]);
  const [dropCounters, setDropCounters] = useState<Record<string, number | Record<string, number>>>({});
  const [deadLetterCount, setDeadLetterCount] = useState<number | null>(null);
  const [deadLetters, setDeadLetters] = useState<Array<Record<string, unknown>>>([]);
  const [replayOpen, setReplayOpen] = useState(false);
  const [replaying, setReplaying] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [localRefresh, setLocalRefresh] = useState(0);

  useEffect(() => {
    return queryCache.onReset(() => {
      setChainResult(null);
      setSinks([]);
      setDropCounters({});
      setDeadLetterCount(null);
      setDeadLetters([]);
      setReplayOpen(false);
      setError(null);
    });
  }, []);

  useEffect(() => {
    if (tab !== 'siem' || !identity) return;
    const ctrl = new AbortController();
    setError(null);
    Promise.all([
      apiRequest<AuditSinksResponse | AuditSinkRow[]>('/api/v1/audit/sinks', { signal: ctrl.signal }),
      apiRequest<PaginatedResponse<Record<string, unknown>> | Array<Record<string, unknown>>>(
        '/api/v1/audit/dead-letter?limit=50',
        { signal: ctrl.signal },
      ),
    ])
      .then(([sRes, dRes]) => {
        if (ctrl.signal.aborted) return;
        if (Array.isArray(sRes)) {
          setSinks(sRes);
          setDropCounters({});
          setDeadLetterCount(null);
        } else {
          setSinks(sRes.sinks ?? sRes.items ?? []);
          setDropCounters(sRes.drop_counters ?? {});
          setDeadLetterCount(typeof sRes.dead_letter_count === 'number' ? sRes.dead_letter_count : null);
        }
        setDeadLetters(Array.isArray(dRes) ? dRes : dRes.items || []);
      })
      .catch((err) => {
        if (!isAbortError(err) && !ctrl.signal.aborted) setError(err);
      });
    return () => ctrl.abort();
  }, [tab, identity, authEpoch, refreshToken, localRefresh]);

  const handleVerifyChain = async () => {
    setVerifying(true);
    setError(null);
    try {
      const res = await apiRequest<Record<string, unknown>>('/api/v1/audit/verify-chain');
      setChainResult(res);
    } catch (err) {
      setError(err);
    } finally {
      setVerifying(false);
    }
  };

  const handleReplayConfirm = async () => {
    setReplaying(true);
    setError(null);
    try {
      await apiRequest('/api/v1/audit/dead-letter/replay', { method: 'POST', body: {} });
      setReplayOpen(false);
      setNotice('Dead-letter replay triggered.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setReplaying(false);
    }
  };

  const columns: ExplorerColumn<AuditLogRow & Record<string, unknown>>[] = [
    {
      key: 'ts',
      label: 'Timestamp',
      sortable: true,
      mono: true,
      render: (r) => formatTimestamp(r.ts),
    },
    { key: 'tool', label: 'Tool', sortable: true, mono: true },
    { key: 'principal_id', label: 'Principal', sortable: true, mono: true },
    {
      key: 'status',
      label: 'Status',
      render: (r) => <StatusBadge label={r.error ? 'error' : String(r.status || 'ok')} />,
    },
    {
      key: 'latency_ms',
      label: 'Latency (ms)',
      sortable: true,
      mono: true,
      render: (r) => (typeof r.latency_ms === 'number' ? r.latency_ms.toFixed(1) : '—'),
    },
    { key: 'results_count', label: 'Rows', sortable: true, mono: true },
    {
      key: 'error',
      label: 'Error',
      render: (r) => <div className="cell-clip">{r.error || '—'}</div>,
    },
  ];

  const chainValid = chainResult
    ? Boolean(chainResult.valid ?? chainResult.chain_valid ?? chainResult.ok)
    : null;

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Audit & SIEM</h1>
          <p className="workspace-subtitle">
            Inspect tamper-evident hash-chained audit logs, verify chain integrity, monitor SIEM sinks, and replay dead letters.
          </p>
        </div>
        <div className="inline-row">
          {chainValid !== null && (
            <StatusBadge label={chainValid ? 'Chain Intact' : 'Chain Invalid'} tone={chainValid ? 'ok' : 'fail'} />
          )}
          <button type="button" className="btn btn-primary" disabled={verifying} onClick={() => void handleVerifyChain()}>
            {verifying ? 'Verifying…' : 'Verify Chain'}
          </button>
        </div>
      </div>

      <div className="subtabs" role="tablist" aria-label="Audit views">
        <button type="button" role="tab" aria-selected={tab === 'explorer'} className="subtab" onClick={() => setTab('explorer')}>
          Audit Explorer
        </button>
        <button type="button" role="tab" aria-selected={tab === 'siem'} className="subtab" onClick={() => setTab('siem')}>
          SIEM & Dead-Letter
        </button>
      </div>

      {error ? <ErrorBanner error={error} principalId={identity?.principal_id} /> : null}
      {notice && (
        <div className="banner banner-ok" role="status">
          <span>{notice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      {tab === 'explorer' && (
        <DataExplorer<AuditLogRow & Record<string, unknown>>
          endpoint="/api/v1/audit/logs"
          cacheKeyPrefix="audit"
          columns={columns}
          filters={AUDIT_FILTERS}
          defaultSort={[{ field: 'ts', dir: 'desc' }]}
          rowKey={(r, i) => String(r.id ?? r.request_id ?? i)}
          exportFilename="audit-logs"
          refreshToken={refreshToken + localRefresh}
          renderDrawer={(row) => (
            <>
              <dl className="kv-list">
                <dt>Timestamp</dt><dd className="mono">{formatTimestamp(row.ts)}</dd>
                <dt>Tool</dt><dd className="mono">{row.tool || '—'}</dd>
                <dt>Principal</dt><dd className="mono">{row.principal_id || '—'}</dd>
                <dt>Request ID</dt><dd className="mono">{row.request_id || '—'}</dd>
                <dt>Latency</dt><dd className="mono">{row.latency_ms ?? '—'} ms</dd>
                <dt>Entry Hash</dt><dd className="mono">{row.entry_hash || '—'}</dd>
                <dt>Prev Hash</dt><dd className="mono">{row.prev_hash || '—'}</dd>
              </dl>
              {row.error && (
                <div className="banner banner-fail">
                  <span>{row.error}</span>
                </div>
              )}
              <div>
                <div className="field-label">Redacted Payload</div>
                <pre className="code-block">{JSON.stringify(row.args ?? row, null, 2)}</pre>
              </div>
            </>
          )}
        />
      )}

      {tab === 'siem' && (
        <div className="explorer">
          <section className="panel">
            <h2 className="panel-title">SIEM Sinks ({sinks.length})</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Sink</th><th>Kind</th><th>Status</th><th>Queue Depth</th><th>Drops</th></tr>
                </thead>
                <tbody>
                  {sinks.length === 0 && (
                    <tr><td colSpan={5} className="workspace-subtitle">No external SIEM sinks configured.</td></tr>
                  )}
                  {sinks.map((s, idx) => {
                    const statusLabel =
                      typeof s.healthy === 'boolean'
                        ? s.healthy
                          ? 'healthy'
                          : 'unhealthy'
                        : s.status || 'unknown';
                    const statusTone =
                      typeof s.healthy === 'boolean'
                        ? s.healthy
                          ? 'ok'
                          : 'fail'
                        : undefined;
                    return (
                      <tr key={s.name || s.target || idx}>
                        <td className="mono">{s.name || s.target || `sink-${idx}`}</td>
                        <td>{s.kind || '—'}</td>
                        <td><StatusBadge label={statusLabel} tone={statusTone} /></td>
                        <td className="mono">{s.queue_depth ?? 0}</td>
                        <td className="mono">{s.drops ?? 0}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {(deadLetterCount !== null || Object.keys(dropCounters).length > 0) && (
              <div className="kpi-grid">
                {deadLetterCount !== null && (
                  <div className="kpi-item">
                    <span className="kpi-label">Dead-Letter Count</span>
                    <span className="kpi-value">{deadLetterCount}</span>
                  </div>
                )}
                {Object.keys(dropCounters).length > 0 && (
                  <div className="kpi-item">
                    <span className="kpi-label">Drop Counters</span>
                    <pre className="code-block">{JSON.stringify(dropCounters, null, 2)}</pre>
                  </div>
                )}
              </div>
            )}
          </section>

          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">Dead-Letter Queue ({deadLetters.length})</h2>
              <button
                type="button"
                className="btn btn-danger btn-sm"
                disabled={deadLetters.length === 0}
                onClick={() => setReplayOpen(true)}
              >
                Replay Dead Letters
              </button>
            </div>
            {deadLetters.length === 0 ? (
              <p className="workspace-subtitle">Dead-letter queue is empty.</p>
            ) : (
              <pre className="code-block">{JSON.stringify(deadLetters, null, 2)}</pre>
            )}
          </section>
        </div>
      )}

      <ConfirmModal
        open={replayOpen}
        targetId={`dead-letter:${deadLetters.length}`}
        tenantId={identity?.tenant_id || ''}
        action="replay_audit_dead_letter"
        title="Replay Dead-Letter Audit Events"
        description="Re-submits redacted dead-letter entries to configured SIEM sinks."
        confirmPhrase="REPLAY DEAD-LETTER"
        confirmLabel="Replay Queue"
        busy={replaying}
        onConfirm={handleReplayConfirm}
        onClose={() => setReplayOpen(false)}
      />
    </>
  );
}
