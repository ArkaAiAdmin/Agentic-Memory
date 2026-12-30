import { useEffect, useState } from 'react';
import { apiRequest, isAbortError } from '../api/client';
import type { BeliefRecord, EmbeddingPoint, KgEdge, KgFact, KgNode, PaginatedResponse } from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { ErrorBanner } from '../components/ErrorBanner';
import { ScatterPlotSvg } from '../components/SparkBars';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type KnowledgeTab = 'graph' | 'facts' | 'beliefs' | 'embeddings';

export default function KnowledgeWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<KnowledgeTab>('graph');
  const [nodes, setNodes] = useState<KgNode[]>([]);
  const [edges, setEdges] = useState<KgEdge[]>([]);
  const [facts, setFacts] = useState<KgFact[]>([]);
  const [beliefs, setBeliefs] = useState<BeliefRecord[]>([]);
  const [points, setPoints] = useState<EmbeddingPoint[]>([]);
  const [selectedPoint, setSelectedPoint] = useState<EmbeddingPoint | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [localRefresh, setLocalRefresh] = useState(0);
  const [supersedeTarget, setSupersedeTarget] = useState<BeliefRecord | null>(null);
  const [supersedeContent, setSupersedeContent] = useState('');
  const [supersedeReason, setSupersedeReason] = useState('');
  const [supersedeBusy, setSupersedeBusy] = useState(false);
  const [retractTarget, setRetractTarget] = useState<BeliefRecord | null>(null);
  const [retractBusy, setRetractBusy] = useState(false);

  useEffect(() => {
    return queryCache.onReset(() => {
      setNodes([]);
      setEdges([]);
      setFacts([]);
      setBeliefs([]);
      setPoints([]);
      setSelectedPoint(null);
      setSupersedeTarget(null);
      setSupersedeContent('');
      setSupersedeReason('');
      setRetractTarget(null);
      setError(null);
    });
  }, []);

  useEffect(() => {
    if (!identity) return;
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);

    if (tab === 'graph') {
      Promise.all([
        apiRequest<{ nodes?: KgNode[]; items?: KgNode[] } | KgNode[]>('/api/v1/kg/nodes?limit=50', { signal: ctrl.signal }),
        apiRequest<{ edges?: KgEdge[]; items?: KgEdge[] } | KgEdge[]>('/api/v1/kg/edges?limit=50', { signal: ctrl.signal }),
      ])
        .then(([nRes, eRes]) => {
          if (ctrl.signal.aborted) return;
          setNodes(Array.isArray(nRes) ? nRes : nRes.nodes ?? nRes.items ?? []);
          setEdges(Array.isArray(eRes) ? eRes : eRes.edges ?? eRes.items ?? []);
        })
        .catch((err) => {
          if (!isAbortError(err) && !ctrl.signal.aborted) setError(err);
        })
        .finally(() => {
          if (!ctrl.signal.aborted) setLoading(false);
        });
    } else if (tab === 'facts') {
      apiRequest<PaginatedResponse<KgFact> | KgFact[]>('/api/v1/kg/facts?limit=50', { signal: ctrl.signal })
        .then((res) => {
          if (!ctrl.signal.aborted) setFacts(Array.isArray(res) ? res : res.items || []);
        })
        .catch((err) => {
          if (!isAbortError(err) && !ctrl.signal.aborted) setError(err);
        })
        .finally(() => {
          if (!ctrl.signal.aborted) setLoading(false);
        });
    } else if (tab === 'beliefs') {
      apiRequest<{ beliefs?: BeliefRecord[]; items?: BeliefRecord[] } | BeliefRecord[]>('/api/v1/beliefs?limit=50', { signal: ctrl.signal })
        .then((res) => {
          if (!ctrl.signal.aborted) setBeliefs(Array.isArray(res) ? res : res.beliefs ?? res.items ?? []);
        })
        .catch((err) => {
          if (!isAbortError(err) && !ctrl.signal.aborted) setError(err);
        })
        .finally(() => {
          if (!ctrl.signal.aborted) setLoading(false);
        });
    } else if (tab === 'embeddings') {
      apiRequest<{ points?: EmbeddingPoint[]; items?: EmbeddingPoint[] }>('/api/v1/kg/embeddings-2d?limit=200', {
        signal: ctrl.signal,
      })
        .then((res) => {
          if (!ctrl.signal.aborted) setPoints(res.points || res.items || []);
        })
        .catch((err) => {
          if (!isAbortError(err) && !ctrl.signal.aborted) setError(err);
        })
        .finally(() => {
          if (!ctrl.signal.aborted) setLoading(false);
        });
    }

    return () => ctrl.abort();
  }, [tab, identity, authEpoch, refreshToken, localRefresh]);

  const actOnBelief = async (id: string, action: 'confirm' | 'pin') => {
    setError(null);
    try {
      await apiRequest(`/api/v1/beliefs/${encodeURIComponent(id)}/${action}`, {
        method: 'POST',
        body: {},
      });
      setNotice(`Applied "${action}" to belief ${id}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    }
  };

  const handleSupersedeSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!supersedeTarget) return;
    const trimmed = supersedeContent.trim();
    if (!trimmed) {
      setError(new Error('Replacement content is required to supersede a belief.'));
      return;
    }
    setSupersedeBusy(true);
    setError(null);
    try {
      await apiRequest(`/api/v1/beliefs/${encodeURIComponent(supersedeTarget.id)}/supersede`, {
        method: 'POST',
        body: {
          content: trimmed,
          reason: supersedeReason.trim() || undefined,
        },
      });
      setNotice(`Superseded belief ${supersedeTarget.id}.`);
      setSupersedeTarget(null);
      setSupersedeContent('');
      setSupersedeReason('');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setSupersedeBusy(false);
    }
  };

  const handleRetractConfirm = async () => {
    if (!retractTarget) return;
    setRetractBusy(true);
    setError(null);
    try {
      await apiRequest(`/api/v1/beliefs/${encodeURIComponent(retractTarget.id)}/retract`, {
        method: 'POST',
        body: {},
      });
      setNotice(`Retracted belief ${retractTarget.id}.`);
      setRetractTarget(null);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setRetractBusy(false);
    }
  };

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Knowledge</h1>
          <p className="workspace-subtitle">
            Inspect entity nodes, typed relationships, temporal facts, belief conflicts, and 2D projected embeddings.
          </p>
        </div>
      </div>

      <div className="subtabs" role="tablist" aria-label="Knowledge views">
        <button type="button" role="tab" aria-selected={tab === 'graph'} className="subtab" onClick={() => setTab('graph')}>
          Graph Explorer
        </button>
        <button type="button" role="tab" aria-selected={tab === 'facts'} className="subtab" onClick={() => setTab('facts')}>
          Facts & Validity
        </button>
        <button type="button" role="tab" aria-selected={tab === 'beliefs'} className="subtab" onClick={() => setTab('beliefs')}>
          Beliefs & Conflicts
        </button>
        <button type="button" role="tab" aria-selected={tab === 'embeddings'} className="subtab" onClick={() => setTab('embeddings')}>
          Embeddings Map
        </button>
      </div>

      {error ? <ErrorBanner error={error} principalId={identity?.principal_id} /> : null}
      {notice && (
        <div className="banner banner-ok" role="status">
          <span>{notice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      {tab === 'graph' && (
        <div className="split-grid">
          <section className="panel">
            <h2 className="panel-title">Nodes ({nodes.length})</h2>
            {loading ? (
              <p className="workspace-subtitle">Loading graph nodes…</p>
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr><th>Label</th><th>Type</th><th>Degree</th></tr>
                  </thead>
                  <tbody>
                    {nodes.length === 0 && (
                      <tr><td colSpan={3} className="workspace-subtitle">No graph nodes available.</td></tr>
                    )}
                    {nodes.map((n, idx) => (
                      <tr key={n.id || idx}>
                        <td>{n.label || n.name || n.id}</td>
                        <td className="mono">{n.entity_type || n.type || 'entity'}</td>
                        <td className="mono">{n.degree ?? '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className="panel">
            <h2 className="panel-title">Edges ({edges.length})</h2>
            {loading ? (
              <p className="workspace-subtitle">Loading graph edges…</p>
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr><th>Source</th><th>Relation</th><th>Target</th></tr>
                  </thead>
                  <tbody>
                    {edges.length === 0 && (
                      <tr><td colSpan={3} className="workspace-subtitle">No graph edges available.</td></tr>
                    )}
                    {edges.map((e, idx) => (
                      <tr key={e.id || idx}>
                        <td className="mono">{e.source || '—'}</td>
                        <td><StatusBadge label={e.predicate || e.relation || 'related'} tone="info" /></td>
                        <td className="mono">{e.target || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      )}

      {tab === 'facts' && (
        <section className="panel">
          <h2 className="panel-title">Temporal Facts</h2>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr><th>Subject</th><th>Predicate</th><th>Object</th><th>Confidence</th><th>Valid From</th><th>Valid Until</th></tr>
              </thead>
              <tbody>
                {facts.length === 0 && (
                  <tr><td colSpan={6} className="workspace-subtitle">{loading ? 'Loading facts…' : 'No facts recorded.'}</td></tr>
                )}
                {facts.map((f, idx) => (
                  <tr key={f.id || idx}>
                    <td>{f.subject || '—'}</td>
                    <td className="mono">{f.predicate || '—'}</td>
                    <td>{f.object || '—'}</td>
                    <td className="mono">{typeof f.confidence === 'number' ? f.confidence.toFixed(2) : '—'}</td>
                    <td className="mono">{String(f.valid_at ?? f.valid_from ?? '—')}</td>
                    <td className="mono">{String(f.invalid_at ?? f.valid_until ?? 'active')}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {tab === 'beliefs' && (
        <div className="explorer">
          {supersedeTarget && (
            <form className="panel" onSubmit={handleSupersedeSubmit}>
              <h2 className="panel-title">Supersede Belief ({supersedeTarget.id})</h2>
              <div className="field">
                <label htmlFor="supersede-content-input" className="field-label">Replacement Content</label>
                <textarea
                  id="supersede-content-input"
                  className="textarea"
                  value={supersedeContent}
                  onChange={(e) => setSupersedeContent(e.target.value)}
                  placeholder="Enter replacement belief statement…"
                  required
                />
              </div>
              <div className="field">
                <label htmlFor="supersede-reason-input" className="field-label">Reason (optional)</label>
                <input
                  id="supersede-reason-input"
                  className="input"
                  value={supersedeReason}
                  onChange={(e) => setSupersedeReason(e.target.value)}
                  placeholder="Why is this belief superseded?"
                />
              </div>
              <div className="inline-row">
                <button type="submit" className="btn btn-primary btn-sm" disabled={supersedeBusy}>
                  {supersedeBusy ? 'Superseding…' : 'Confirm Supersede'}
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => {
                    setSupersedeTarget(null);
                    setSupersedeContent('');
                    setSupersedeReason('');
                  }}
                >
                  Cancel
                </button>
              </div>
            </form>
          )}
          <section className="panel">
            <h2 className="panel-title">Beliefs & Conflicts</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Statement</th><th>Status</th><th>Confidence</th><th>Actions</th></tr>
                </thead>
                <tbody>
                  {beliefs.length === 0 && (
                    <tr><td colSpan={4} className="workspace-subtitle">{loading ? 'Loading beliefs…' : 'No belief assertions found.'}</td></tr>
                  )}
                  {beliefs.map((b) => (
                    <tr key={b.id}>
                      <td>{b.content || b.statement || b.claim || b.subject || b.id}</td>
                      <td><StatusBadge label={b.status || 'active'} /></td>
                      <td className="mono">{typeof b.confidence === 'number' ? b.confidence.toFixed(2) : '—'}</td>
                      <td>
                        <div className="inline-row">
                          <button type="button" className="btn btn-sm" onClick={() => void actOnBelief(b.id, 'confirm')}>Confirm</button>
                          <button type="button" className="btn btn-sm" onClick={() => void actOnBelief(b.id, 'pin')}>Pin</button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => {
                              setSupersedeTarget(b);
                              setSupersedeContent('');
                              setSupersedeReason('');
                            }}
                          >
                            Supersede
                          </button>
                          <button type="button" className="btn btn-danger btn-sm" onClick={() => setRetractTarget(b)}>Retract</button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}

      {tab === 'embeddings' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Embeddings 2D Projection</h2>
            <span className="badge">{points.length} points</span>
          </div>
          {loading ? (
            <p className="workspace-subtitle">Loading server-projected coordinates…</p>
          ) : (
            <ScatterPlotSvg points={points} onSelect={setSelectedPoint} />
          )}
          {selectedPoint && (
            <dl className="kv-list">
              <dt>Point ID</dt><dd className="mono">{selectedPoint.id}</dd>
              <dt>Label</dt><dd>{selectedPoint.label || '—'}</dd>
              <dt>Coordinates</dt><dd className="mono">({selectedPoint.x.toFixed(4)}, {selectedPoint.y.toFixed(4)})</dd>
            </dl>
          )}
        </section>
      )}

      <ConfirmModal
        open={Boolean(retractTarget)}
        targetId={retractTarget?.id || ''}
        tenantId={identity?.tenant_id || ''}
        action="retract_belief"
        title="Retract Belief Assertion"
        description="Marks the selected belief assertion as retracted in the active tenant."
        confirmPhrase={retractTarget ? `RETRACT ${retractTarget.id}` : ''}
        confirmLabel="Retract Belief"
        busy={retractBusy}
        onConfirm={handleRetractConfirm}
        onClose={() => setRetractTarget(null)}
      />
    </>
  );
}
