import { useEffect, useState } from 'react';
import { apiRequest, formatTimestamp, isAbortError } from '../api/client';
import type { MemoryRecord, QualityReport, SearchHit } from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { DataExplorer } from '../components/DataExplorer';
import type { ExplorerColumn, ExplorerFilterDef } from '../components/DataExplorer';
import { ErrorBanner } from '../components/ErrorBanner';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type MemoriesTab = 'explorer' | 'search' | 'quality';

const MEMORY_FILTERS: ExplorerFilterDef[] = [
  {
    key: 'category',
    label: 'Category',
    type: 'select',
    options: [
      { value: 'decisions', label: 'decisions' },
      { value: 'lessons', label: 'lessons' },
      { value: 'projects', label: 'projects' },
      { value: 'preferences', label: 'preferences' },
      { value: 'sessions', label: 'sessions' },
    ],
  },
  {
    key: 'tier',
    label: 'Tier',
    type: 'select',
    options: [
      { value: 'hot', label: 'hot' },
      { value: 'warm', label: 'warm' },
      { value: 'cold', label: 'cold' },
    ],
  },
  {
    key: 'pinned',
    label: 'Pinned',
    type: 'select',
    options: [
      { value: 'true', label: 'Pinned' },
      { value: 'false', label: 'Unpinned' },
    ],
  },
  {
    key: 'include_deleted',
    label: 'Deleted',
    type: 'select',
    options: [
      { value: 'true', label: 'Include deleted' },
      { value: 'false', label: 'Active only' },
    ],
  },
  {
    key: 'data_subject_sub',
    label: 'Subject',
    type: 'text',
    placeholder: 'Subject ID…',
  },
];

export default function MemoriesWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<MemoriesTab>('explorer');
  const [localRefresh, setLocalRefresh] = useState(0);
  const [actionError, setActionError] = useState<unknown>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);

  // Create modal / inline panel
  const [creating, setCreating] = useState(false);
  const [newContent, setNewContent] = useState('');
  const [newCategory, setNewCategory] = useState('decisions');
  const [newTier, setNewTier] = useState('warm');
  const [newImportance, setNewImportance] = useState(3);
  const [newSubject, setNewSubject] = useState('');

  // Edit drawer state
  const [editContent, setEditContent] = useState('');
  const [editTier, setEditTier] = useState('warm');
  const [editId, setEditId] = useState<string | null>(null);

  // Destructive delete modal
  const [deleteTarget, setDeleteTarget] = useState<MemoryRecord | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [closeDrawerSignal, setCloseDrawerSignal] = useState(0);

  // Search Workbench
  const [searchQuery, setSearchQuery] = useState('');
  const [searchMode, setSearchMode] = useState<'fts' | 'vector' | 'hybrid'>('hybrid');
  const [searchHits, setSearchHits] = useState<SearchHit[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchErr, setSearchErr] = useState<unknown>(null);

  // Quality & Cleanup
  const [quality, setQuality] = useState<QualityReport | null>(null);
  const [qualityErr, setQualityErr] = useState<unknown>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [mergeTarget, setMergeTarget] = useState<string[] | null>(null);
  const [merging, setMerging] = useState(false);

  useEffect(() => {
    return queryCache.onReset(() => {
      setDeleteTarget(null);
      setMergeTarget(null);
      setSearchHits([]);
      setQuality(null);
      setActionError(null);
      setActionNotice(null);
    });
  }, []);

  useEffect(() => {
    if (tab !== 'quality' || !identity) return;
    const ctrl = new AbortController();
    setQualityLoading(true);
    setQualityErr(null);
    apiRequest<QualityReport>('/api/v1/memories/quality', { signal: ctrl.signal })
      .then((res) => {
        if (!ctrl.signal.aborted) setQuality(res);
      })
      .catch((err) => {
        if (!isAbortError(err) && !ctrl.signal.aborted) setQualityErr(err);
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setQualityLoading(false);
      });
    return () => ctrl.abort();
  }, [tab, identity, authEpoch, refreshToken, localRefresh]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newContent.trim()) {
      setActionError(new Error('Memory content cannot be empty.'));
      return;
    }
    setActionError(null);
    try {
      await apiRequest('/api/v1/memories', {
        method: 'POST',
        body: {
          content: newContent.trim(),
          category: newCategory,
          tier: newTier,
          importance: Math.min(5, Math.max(1, Math.round(newImportance))),
          data_subject_sub: newSubject.trim() || undefined,
        },
      });
      setNewContent('');
      setNewSubject('');
      setCreating(false);
      setActionNotice('Memory created.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setActionError(err);
    }
  };

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!searchQuery.trim()) return;
    setSearching(true);
    setSearchErr(null);
    try {
      const res = await apiRequest<{ items?: SearchHit[]; results?: SearchHit[] }>(
        '/api/v1/memories/search',
        {
          method: 'POST',
          body: { query: searchQuery.trim(), mode: searchMode, limit: 25, include_global: true },
        },
      );
      setSearchHits(res.items || res.results || []);
    } catch (err) {
      setSearchErr(err);
      setSearchHits([]);
    } finally {
      setSearching(false);
    }
  };

  const handleDeleteConfirm = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await apiRequest(`/api/v1/memories/${encodeURIComponent(deleteTarget.id)}`, {
        method: 'DELETE',
      });
      setDeleteTarget(null);
      setEditId(null);
      setCloseDrawerSignal((n) => n + 1);
      setActionNotice(`Soft-deleted memory ${deleteTarget.id}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setActionError(err);
    } finally {
      setDeleting(false);
    }
  };

  const handleMergeConfirm = async () => {
    if (!mergeTarget || mergeTarget.length < 2) return;
    setMerging(true);
    try {
      await apiRequest('/api/v1/memories/merge', {
        method: 'POST',
        body: { keep_id: mergeTarget[0], merge_ids: mergeTarget.slice(1), confirm: true },
      });
      setMergeTarget(null);
      setActionNotice('Duplicate memories merged.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setActionError(err);
    } finally {
      setMerging(false);
    }
  };

  const columns: ExplorerColumn<MemoryRecord & Record<string, unknown>>[] = [
    {
      key: 'id',
      label: 'ID',
      mono: true,
      render: (row) => <span className="mono">{row.id.slice(0, 12)}</span>,
    },
    {
      key: 'content',
      label: 'Content',
      render: (row) => <div className="cell-clip">{row.content}</div>,
    },
    { key: 'category', label: 'Category', sortable: true },
    {
      key: 'tier',
      label: 'Tier',
      sortable: true,
      render: (row) => <StatusBadge label={String(row.tier || 'unassigned')} tone="neutral" />,
    },
    { key: 'importance', label: 'Imp', sortable: true, mono: true },
    {
      key: 'fitness_score',
      label: 'Fitness',
      sortable: true,
      mono: true,
      render: (row) =>
        typeof row.fitness_score === 'number' ? row.fitness_score.toFixed(2) : '—',
    },
    {
      key: 'created_at',
      label: 'Created',
      sortable: true,
      mono: true,
      render: (row) => formatTimestamp(row.created_at),
    },
  ];

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Memories</h1>
          <p className="workspace-subtitle">
            Browse, edit, search, pin, archive, soft-delete, and deduplicate tenant-scoped memory records.
          </p>
        </div>
        {tab === 'explorer' && (
          <button type="button" className="btn btn-primary" onClick={() => setCreating((v) => !v)}>
            {creating ? 'Cancel' : 'New Memory'}
          </button>
        )}
      </div>

      <div className="subtabs" role="tablist" aria-label="Memories views">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'explorer'}
          className="subtab"
          onClick={() => setTab('explorer')}
        >
          Explorer
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'search'}
          className="subtab"
          onClick={() => setTab('search')}
        >
          Search Workbench
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'quality'}
          className="subtab"
          onClick={() => setTab('quality')}
        >
          Quality & Cleanup
        </button>
      </div>

      {actionError ? <ErrorBanner error={actionError} principalId={identity?.principal_id} /> : null}
      {actionNotice && (
        <div className="banner banner-ok" role="status">
          <span>{actionNotice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setActionNotice(null)}>
            Dismiss
          </button>
        </div>
      )}

      {tab === 'explorer' && creating && (
        <form className="panel" onSubmit={handleCreate}>
          <h2 className="panel-title">Create Memory</h2>
          <div className="field">
            <label htmlFor="new-memory-content" className="field-label">Content</label>
            <textarea
              id="new-memory-content"
              className="textarea"
              value={newContent}
              onChange={(e) => setNewContent(e.target.value)}
              placeholder="Enter memory content…"
            />
          </div>
          <div className="form-grid">
            <label className="field">
              <span className="field-label">Category</span>
              <input className="input" value={newCategory} onChange={(e) => setNewCategory(e.target.value)} />
            </label>
            <label className="field">
              <span className="field-label">Tier</span>
              <select className="select" value={newTier} onChange={(e) => setNewTier(e.target.value)}>
                <option value="hot">hot</option>
                <option value="warm">warm</option>
                <option value="cold">cold</option>
              </select>
            </label>
            <label className="field">
              <span className="field-label">Importance (1–5)</span>
              <input
                type="number"
                min={1}
                max={5}
                className="input mono"
                value={newImportance}
                onChange={(e) => setNewImportance(Number(e.target.value))}
              />
            </label>
            <label className="field">
              <span className="field-label">Data Subject (optional)</span>
              <input className="input mono" value={newSubject} onChange={(e) => setNewSubject(e.target.value)} />
            </label>
          </div>
          <div className="inline-row">
            <button type="submit" className="btn btn-primary">Save Memory</button>
            <button type="button" className="btn" onClick={() => setCreating(false)}>Cancel</button>
          </div>
        </form>
      )}

      {tab === 'explorer' && (
        <DataExplorer<MemoryRecord & Record<string, unknown>>
          endpoint="/api/v1/memories"
          cacheKeyPrefix="memories"
          columns={columns}
          filters={MEMORY_FILTERS}
          defaultSort={[{ field: 'created_at', dir: 'desc' }]}
          rowKey={(row) => row.id}
          exportFilename="memories"
          refreshToken={refreshToken + localRefresh}
          closeDrawerSignal={closeDrawerSignal}
          renderDrawer={(row, close, refresh) => {
            const isEditing = editId === row.id;
            return (
              <>
                <dl className="kv-list">
                  <dt>ID</dt><dd className="mono">{row.id}</dd>
                  <dt>Category</dt><dd>{row.category || '—'}</dd>
                  <dt>Tier</dt><dd>{row.tier || '—'}</dd>
                  <dt>Importance</dt><dd className="mono">{row.importance ?? '—'}</dd>
                  <dt>Pinned</dt><dd>{row.pinned ? 'Yes' : 'No'}</dd>
                  <dt>Created</dt><dd className="mono">{formatTimestamp(row.created_at)}</dd>
                  <dt>Updated</dt><dd className="mono">{formatTimestamp(row.updated_at)}</dd>
                </dl>
                {isEditing ? (
                  <div className="field">
                    <label className="field-label">Edit Content</label>
                    <textarea className="textarea" value={editContent} onChange={(e) => setEditContent(e.target.value)} />
                    <label className="field-label">Tier</label>
                    <select className="select" value={editTier} onChange={(e) => setEditTier(e.target.value)}>
                      <option value="hot">hot</option>
                      <option value="warm">warm</option>
                      <option value="cold">cold</option>
                    </select>
                    <div className="inline-row">
                      <button
                        type="button"
                        className="btn btn-primary btn-sm"
                        onClick={async () => {
                          try {
                            await apiRequest(`/api/v1/memories/${encodeURIComponent(row.id)}`, {
                              method: 'PATCH',
                              body: { content: editContent, tier: editTier },
                            });
                            setEditId(null);
                            setActionNotice(`Updated memory ${row.id}.`);
                            refresh();
                            close();
                          } catch (err) {
                            setActionError(err);
                          }
                        }}
                      >
                        Save
                      </button>
                      <button type="button" className="btn btn-sm" onClick={() => setEditId(null)}>
                        Cancel
                      </button>
                    </div>
                  </div>
                ) : (
                  <pre className="code-block">{row.content}</pre>
                )}
                <div className="inline-row">
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => {
                      setEditId(row.id);
                      setEditContent(row.content);
                      setEditTier(String(row.tier || 'warm'));
                    }}
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={async () => {
                      try {
                        await apiRequest(`/api/v1/memories/${encodeURIComponent(row.id)}`, {
                          method: 'PATCH',
                          body: { pinned: !row.pinned },
                        });
                        setActionNotice(row.pinned ? 'Memory unpinned.' : 'Memory pinned.');
                        refresh();
                      } catch (err) {
                        setActionError(err);
                      }
                    }}
                  >
                    {row.pinned ? 'Unpin' : 'Pin'}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={async () => {
                      try {
                        await apiRequest(`/api/v1/memories/${encodeURIComponent(row.id)}`, {
                          method: 'PATCH',
                          body: { tier: 'cold' },
                        });
                        setActionNotice('Memory archived to cold tier.');
                        refresh();
                      } catch (err) {
                        setActionError(err);
                      }
                    }}
                  >
                    Archive
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={async () => {
                      try {
                        await apiRequest(`/api/v1/memories/${encodeURIComponent(row.id)}/feedback`, {
                          method: 'POST',
                          body: { signal: 'helpful' },
                        });
                        setActionNotice('Recorded positive CTR feedback.');
                      } catch (err) {
                        setActionError(err);
                      }
                    }}
                  >
                    CTR +1
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger btn-sm"
                    onClick={() => setDeleteTarget(row)}
                  >
                    Soft Delete
                  </button>
                </div>
              </>
            );
          }}
        />
      )}

      {tab === 'search' && (
        <section className="panel">
          <form className="inline-row" onSubmit={handleSearch}>
            <input
              type="search"
              className="input"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search memories…"
              aria-label="Search query"
            />
            <select
              className="select"
              aria-label="Search mode"
              value={searchMode}
              onChange={(e) => setSearchMode(e.target.value as 'fts' | 'vector' | 'hybrid')}
            >
              <option value="hybrid">Hybrid</option>
              <option value="fts">FTS5</option>
              <option value="vector">Vector</option>
            </select>
            <button type="submit" className="btn btn-primary" disabled={searching}>
              {searching ? 'Searching…' : 'Search'}
            </button>
          </form>
          {searchErr ? <ErrorBanner error={searchErr} principalId={identity?.principal_id} /> : null}
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Content</th>
                  <th>Category</th>
                  <th>Score</th>
                </tr>
              </thead>
              <tbody>
                {searchHits.length === 0 && (
                  <tr>
                    <td colSpan={4} className="workspace-subtitle">
                      {searching ? 'Running query…' : 'Enter a query to compare FTS, vector, or hybrid retrieval.'}
                    </td>
                  </tr>
                )}
                {searchHits.map((hit) => (
                  <tr key={hit.id}>
                    <td className="mono">{hit.id.slice(0, 12)}</td>
                    <td>{hit.content}</td>
                    <td>{hit.category || '—'}</td>
                    <td className="mono">{typeof hit.score === 'number' ? hit.score.toFixed(4) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {tab === 'quality' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Quality & Duplicate Cleanup</h2>
          </div>
          {qualityErr ? <ErrorBanner error={qualityErr} principalId={identity?.principal_id} /> : null}
          {qualityLoading && <p className="workspace-subtitle">Computing quality metrics…</p>}
          {!qualityLoading && quality && (() => {
            const buckets = quality.staleness_buckets;
            const staleCount = buckets
              ? (buckets.d30_90 ?? 0) + (buckets.gt_90d ?? 0)
              : (quality.stale_count ?? 0);
            const duplicateGroups = quality.near_duplicates
              ? quality.near_duplicates.map((d) => ({
                  ids: [d.id_a, d.id_b],
                  similarity: d.similarity,
                  preview: d.preview,
                }))
              : (quality.duplicate_groups || []);
            return (
              <>
                <div className="kpi-grid">
                  {buckets && (
                    <>
                      <div className="kpi-item">
                        <span className="kpi-label">Fresh (&lt; 30d)</span>
                        <span className="kpi-value">{buckets.lt_30d ?? 0}</span>
                      </div>
                      <div className="kpi-item">
                        <span className="kpi-label">Aging (30–90d)</span>
                        <span className="kpi-value">{buckets.d30_90 ?? 0}</span>
                      </div>
                      <div className="kpi-item">
                        <span className="kpi-label">Stale (&gt; 90d)</span>
                        <span className="kpi-value">{buckets.gt_90d ?? 0}</span>
                      </div>
                    </>
                  )}
                  <div className="kpi-item">
                    <span className="kpi-label">Stale Candidates</span>
                    <span className="kpi-value">{staleCount}</span>
                  </div>
                  <div className="kpi-item">
                    <span className="kpi-label">Duplicate Pairs</span>
                    <span className="kpi-value">{duplicateGroups.length}</span>
                  </div>
                </div>
                {duplicateGroups.length === 0 ? (
                  <p className="workspace-subtitle">No duplicate memory pairs detected.</p>
                ) : (
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>IDs</th>
                          <th>Similarity</th>
                          <th>Preview</th>
                          <th>Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {duplicateGroups.map((grp, idx) => (
                          <tr key={`${grp.ids.join('-')}-${idx}`}>
                            <td className="mono">{grp.ids.join(', ')}</td>
                            <td className="mono">
                              {typeof grp.similarity === 'number' ? grp.similarity.toFixed(3) : '—'}
                            </td>
                            <td>{grp.preview || '—'}</td>
                            <td>
                              <button
                                type="button"
                                className="btn btn-sm btn-danger"
                                onClick={() => setMergeTarget(grp.ids)}
                              >
                                Merge
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </>
            );
          })()}
        </section>
      )}

      <ConfirmModal
        open={Boolean(deleteTarget)}
        targetId={deleteTarget?.id || ''}
        tenantId={identity?.tenant_id || ''}
        action="soft_delete_memory"
        title="Soft-Delete Memory"
        description="This marks the selected memory as deleted and removes it from default retrieval."
        confirmPhrase={deleteTarget ? `DELETE ${deleteTarget.id}` : ''}
        confirmLabel="Soft Delete"
        busy={deleting}
        onConfirm={handleDeleteConfirm}
        onClose={() => setDeleteTarget(null)}
      />

      <ConfirmModal
        open={Boolean(mergeTarget && mergeTarget.length >= 2)}
        targetId={mergeTarget ? mergeTarget.join(',') : ''}
        tenantId={identity?.tenant_id || ''}
        action="merge_memories"
        title="Merge Duplicate Memories"
        description="Consolidate selected duplicate records into the primary memory ID."
        confirmPhrase={mergeTarget ? `MERGE ${mergeTarget[0]}` : ''}
        confirmLabel="Merge Records"
        busy={merging}
        onConfirm={handleMergeConfirm}
        onClose={() => setMergeTarget(null)}
      />
    </>
  );
}
