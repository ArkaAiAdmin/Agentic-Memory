import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiDownload, apiRequest, buildQueryString, isAbortError } from '../api/client';
import type { PaginatedResponse, SortSpec } from '../api/types';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';
import { ErrorBanner } from './ErrorBanner';
import { IconClose, IconDownload, IconSearch } from './Icons';

export interface ExplorerColumn<T> {
  key: string;
  label: string;
  sortable?: boolean;
  mono?: boolean;
  render?: (row: T) => React.ReactNode;
}

export interface ExplorerFilterDef {
  key: string;
  label: string;
  type: 'select' | 'text' | 'number';
  options?: Array<{ value: string; label: string }>;
  placeholder?: string;
}

export interface DataExplorerProps<T extends Record<string, unknown>> {
  endpoint: string;
  cacheKeyPrefix: string;
  columns: ExplorerColumn<T>[];
  rowKey: (row: T, index: number) => string;
  filters?: ExplorerFilterDef[];
  defaultSort?: SortSpec[];
  defaultLimit?: number;
  searchPlaceholder?: string;
  showTimeRange?: boolean;
  enableExport?: boolean;
  exportFilename?: string;
  syncUrl?: boolean;
  refreshToken?: number;
  closeDrawerSignal?: number;
  emptyTitle?: string;
  emptyDescription?: string;
  toolbarExtra?: React.ReactNode;
  renderDrawer?: (row: T, close: () => void, refresh: () => void) => React.ReactNode;
}

const TIME_PRESETS = [
  { id: '1h', label: '1h', ms: 3600_000 },
  { id: '24h', label: '24h', ms: 86_400_000 },
  { id: '7d', label: '7d', ms: 7 * 86_400_000 },
  { id: '30d', label: '30d', ms: 30 * 86_400_000 },
  { id: '90d', label: '90d', ms: 90 * 86_400_000 },
  { id: 'all', label: 'All', ms: 0 },
  { id: 'custom', label: 'Custom', ms: -1 },
] as const;

export function serializeSort(sorts: SortSpec[]): string {
  return sorts.map((s) => (s.dir === 'desc' ? `-${s.field}` : s.field)).join(',');
}

export function parseSortParam(raw: string | null): SortSpec[] {
  if (!raw) return [];
  return raw
    .split(',')
    .map((tok) => tok.trim())
    .filter(Boolean)
    .map((tok) =>
      tok.startsWith('-')
        ? { field: tok.slice(1), dir: 'desc' as const }
        : { field: tok, dir: 'asc' as const },
    );
}

export function sanitizeSortSpecs(
  specs: SortSpec[],
  allowedFields: ReadonlySet<string>,
): SortSpec[] {
  const seen = new Set<string>();
  const out: SortSpec[] = [];
  for (const s of specs) {
    const field = s.field.trim();
    if (!field || !allowedFields.has(field) || seen.has(field)) continue;
    seen.add(field);
    out.push({ field, dir: s.dir === 'asc' ? 'asc' : 'desc' });
  }
  return out;
}

export function nextSortSpecs(
  current: SortSpec[],
  field: string,
  multi: boolean,
): SortSpec[] {
  const existingIdx = current.findIndex((s) => s.field === field);
  if (!multi) {
    if (existingIdx === -1) return [{ field, dir: 'desc' }];
    const existing = current[existingIdx];
    if (existing.dir === 'desc') return [{ field, dir: 'asc' }];
    return [];
  }
  const copy = [...current];
  if (existingIdx === -1) {
    copy.push({ field, dir: 'desc' });
    return copy;
  }
  if (copy[existingIdx].dir === 'desc') {
    copy[existingIdx] = { field, dir: 'asc' };
    return copy;
  }
  copy.splice(existingIdx, 1);
  return copy;
}

export function DataExplorer<T extends Record<string, unknown>>({
  endpoint,
  cacheKeyPrefix,
  columns,
  rowKey,
  filters = [],
  defaultSort = [],
  defaultLimit = 50,
  searchPlaceholder = 'Search… (/)',
  showTimeRange = true,
  enableExport = true,
  exportFilename = 'export',
  syncUrl = true,
  refreshToken = 0,
  closeDrawerSignal,
  emptyTitle = 'No matching records',
  emptyDescription = 'Adjust your search query or clear active filters to see results.',
  toolbarExtra,
  renderDrawer,
}: DataExplorerProps<T>) {
  const { identity, authEpoch } = useAuth();
  const initialUrl = useMemo(() => new URLSearchParams(syncUrl ? window.location.search : ''), [syncUrl]);

  const [searchDraft, setSearchDraft] = useState(() => initialUrl.get('q') || '');
  const [debouncedQ, setDebouncedQ] = useState(() => initialUrl.get('q') || '');
  const prevQRef = useRef(debouncedQ);
  const [filterValues, setFilterValues] = useState<Record<string, string>>(() => {
    const out: Record<string, string> = {};
    for (const f of filters) {
      const v = initialUrl.get(f.key);
      if (v) out[f.key] = v;
    }
    return out;
  });
  const allowedSortKey = columns
    .filter((c) => c.sortable)
    .map((c) => c.key)
    .sort()
    .join(',');
  const allowedSortFields = useMemo(
    () => new Set(allowedSortKey ? allowedSortKey.split(',') : []),
    [allowedSortKey],
  );
  const defaultSortRef = useRef(defaultSort);
  defaultSortRef.current = defaultSort;

  const [sorts, setSorts] = useState<SortSpec[]>(() => {
    const parsed = sanitizeSortSpecs(parseSortParam(initialUrl.get('sort')), allowedSortFields);
    if (parsed.length > 0) return parsed;
    return sanitizeSortSpecs(defaultSort, allowedSortFields);
  });

  useEffect(() => {
    setSorts((curr) => {
      const cleaned = sanitizeSortSpecs(curr, allowedSortFields);
      if (cleaned.length === curr.length) return curr;
      return cleaned.length > 0 ? cleaned : sanitizeSortSpecs(defaultSortRef.current, allowedSortFields);
    });
  }, [allowedSortKey, allowedSortFields]);
  const [limit, setLimit] = useState<number>(() => {
    const n = Number(initialUrl.get('limit'));
    return [25, 50, 100, 250].includes(n) ? n : defaultLimit;
  });
  const [offset, setOffset] = useState<number>(() => {
    const n = Number(initialUrl.get('offset'));
    return Number.isFinite(n) && n >= 0 ? Math.floor(n) : 0;
  });
  const [timePreset, setTimePreset] = useState<string>(() => (initialUrl.get('since') ? 'custom' : 'all'));
  const [customSince, setCustomSince] = useState(() => initialUrl.get('since') || '');
  const [customUntil, setCustomUntil] = useState(() => initialUrl.get('until') || '');

  const [rows, setRows] = useState<T[]>([]);
  const [total, setTotal] = useState<number>(0);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<unknown>(null);
  const [selectedIndex, setSelectedIndex] = useState<number>(-1);
  const [drawerRow, setDrawerRow] = useState<T | null>(null);
  const [exportOpen, setExportOpen] = useState(false);
  const [localRefresh, setLocalRefresh] = useState(0);
  const searchRef = useRef<HTMLInputElement | null>(null);
  const drawerRef = useRef<HTMLElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const wasDrawerOpenRef = useRef(false);
  const prevCloseSignalRef = useRef(closeDrawerSignal);

  useEffect(() => {
    if (closeDrawerSignal !== undefined && closeDrawerSignal !== prevCloseSignalRef.current) {
      prevCloseSignalRef.current = closeDrawerSignal;
      setDrawerRow(null);
    }
  }, [closeDrawerSignal]);

  useEffect(() => {
    const isOpen = Boolean(drawerRow && renderDrawer);
    if (isOpen && !wasDrawerOpenRef.current) {
      previousFocusRef.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
      wasDrawerOpenRef.current = true;
      window.setTimeout(() => {
        drawerRef.current?.focus();
      }, 0);
    } else if (!isOpen && wasDrawerOpenRef.current) {
      wasDrawerOpenRef.current = false;
      const prev = previousFocusRef.current;
      previousFocusRef.current = null;
      if (prev && typeof prev.focus === 'function') {
        prev.focus();
      }
    }
  }, [drawerRow, renderDrawer]);

  useEffect(() => {
    return queryCache.onReset(() => {
      setRows([]);
      setTotal(0);
      setDrawerRow(null);
      setSelectedIndex(-1);
      setError(null);
    });
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      const next = searchDraft.trim();
      setDebouncedQ(next);
      if (prevQRef.current !== next) {
        prevQRef.current = next;
        setOffset(0);
      }
    }, 250);
    return () => window.clearTimeout(timer);
  }, [searchDraft]);

  const effectiveRange = useMemo(() => {
    if (!showTimeRange || timePreset === 'all') return { since: undefined, until: undefined };
    if (timePreset === 'custom') {
      return {
        since: customSince.trim() || undefined,
        until: customUntil.trim() || undefined,
      };
    }
    const preset = TIME_PRESETS.find((p) => p.id === timePreset);
    if (!preset || preset.ms <= 0) return { since: undefined, until: undefined };
    return {
      since: new Date(Date.now() - preset.ms).toISOString(),
      until: undefined,
    };
  }, [showTimeRange, timePreset, customSince, customUntil]);

  const queryString = useMemo(() => {
    const params: Record<string, string | number | undefined> = {
      q: debouncedQ || undefined,
      sort: sorts.length > 0 ? serializeSort(sorts) : undefined,
      limit,
      offset,
      since: effectiveRange.since,
      until: effectiveRange.until,
    };
    for (const [k, v] of Object.entries(filterValues)) {
      if (v) params[k] = v;
    }
    return buildQueryString(params);
  }, [debouncedQ, sorts, limit, offset, effectiveRange, filterValues]);

  useEffect(() => {
    if (!syncUrl) return;
    const nextUrl = new URL(window.location.href);
    const keepWs = nextUrl.searchParams.get('ws');
    const keepTab = nextUrl.searchParams.get('tab');
    const sp = new URLSearchParams(queryString.replace(/^\?/, ''));
    if (keepWs) sp.set('ws', keepWs);
    if (keepTab) sp.set('tab', keepTab);
    nextUrl.search = sp.toString();
    window.history.replaceState({}, '', nextUrl.toString());
  }, [queryString, syncUrl]);

  const triggerRefresh = useCallback(() => setLocalRefresh((n) => n + 1), []);

  useEffect(() => {
    if (!identity) return;
    const cacheKey = `${cacheKeyPrefix}:${endpoint}${queryString}`;
    const expectedEpoch = queryCache.getAuthEpoch();
    const cached = queryCache.get<PaginatedResponse<T>>(identity, cacheKey);
    if (cached && localRefresh === 0 && refreshToken === 0) {
      setRows(cached.items);
      setTotal(cached.total);
      setLoading(false);
    }

    const ctrl = new AbortController();
    setLoading(true);
    setError(null);
    apiRequest<PaginatedResponse<T> | T[]>(`${endpoint}${queryString}`, { signal: ctrl.signal })
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const normalized: PaginatedResponse<T> = Array.isArray(res)
          ? { items: res, total: res.length, limit, offset }
          : {
              items: Array.isArray(res.items) ? res.items : [],
              total: typeof res.total === 'number' ? res.total : 0,
              limit: res.limit ?? limit,
              offset: res.offset ?? offset,
              sort: res.sort,
              meta: res.meta,
            };
        queryCache.set(identity, cacheKey, normalized, expectedEpoch);
        setRows(normalized.items);
        setTotal(normalized.total);
        setSelectedIndex(normalized.items.length > 0 ? 0 : -1);
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || ctrl.signal.aborted) return;
        setRows([]);
        setTotal(0);
        setError(err);
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoading(false);
      });

    return () => ctrl.abort();
  }, [identity, authEpoch, endpoint, cacheKeyPrefix, queryString, limit, offset, refreshToken, localRefresh]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inInput = Boolean(
        target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT'),
      );
      const inInteractive = Boolean(
        target &&
          (inInput ||
            target.tagName === 'BUTTON' ||
            target.tagName === 'A' ||
            target.getAttribute('role') === 'button' ||
            target.closest('button, a, [role="button"]')),
      );
      if (e.key === 'Tab' && drawerRow && drawerRef.current) {
        const focusables = drawerRef.current.querySelectorAll<HTMLElement>(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        );
        if (focusables.length > 0) {
          const first = focusables[0];
          const last = focusables[focusables.length - 1];
          if (e.shiftKey && (document.activeElement === first || document.activeElement === drawerRef.current)) {
            e.preventDefault();
            last.focus();
          } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
          }
        }
        return;
      }
      if (e.key === '/' && !inInput && !e.metaKey && !e.ctrlKey) {
        e.preventDefault();
        searchRef.current?.focus();
      } else if (e.key === 'Escape') {
        setDrawerRow(null);
        setExportOpen(false);
      } else if (!inInput && !drawerRow && rows.length > 0 && renderDrawer) {
        if (e.key === 'j') {
          setSelectedIndex((i) => Math.min(rows.length - 1, i + 1));
        } else if (e.key === 'k') {
          setSelectedIndex((i) => Math.max(0, i - 1));
        } else if (e.key === 'Enter' && !inInteractive && selectedIndex >= 0 && rows[selectedIndex]) {
          e.preventDefault();
          setDrawerRow(rows[selectedIndex]);
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [rows, selectedIndex, renderDrawer, drawerRow]);

  const hasActiveFilters =
    Boolean(debouncedQ) ||
    Object.values(filterValues).some(Boolean) ||
    (showTimeRange && timePreset !== 'all');

  const resetFilters = () => {
    setSearchDraft('');
    setDebouncedQ('');
    prevQRef.current = '';
    setFilterValues({});
    setTimePreset('all');
    setCustomSince('');
    setCustomUntil('');
    setOffset(0);
  };

  const handleSortClick = (field: string, shiftKey: boolean) => {
    setSorts((curr) => nextSortSpecs(curr, field, shiftKey));
    setOffset(0);
  };

  const handleExport = async (format: 'csv' | 'json') => {
    setExportOpen(false);
    const sep = queryString ? '&' : '?';
    try {
      await apiDownload(`${endpoint}${queryString}${sep}format=${format}`, `${exportFilename}.${format}`);
    } catch (err) {
      setError(err);
    }
  };

  const startRow = total === 0 ? 0 : offset + 1;
  const endRow = Math.min(total, offset + rows.length);
  const canPrev = offset > 0;
  const canNext = offset + limit < total;

  return (
    <div className="explorer">
      <div className="explorer-toolbar">
        <div className="explorer-search">
          <span className="explorer-search-icon">
            <IconSearch size={14} />
          </span>
          <input
            ref={searchRef}
            type="search"
            className="input"
            aria-label="Search table"
            value={searchDraft}
            onChange={(e) => setSearchDraft(e.target.value)}
            placeholder={searchPlaceholder}
          />
          {searchDraft && (
            <button
              type="button"
              className="btn btn-ghost btn-sm explorer-search-clear"
              aria-label="Clear search"
              onClick={() => {
                setSearchDraft('');
                setDebouncedQ('');
                prevQRef.current = '';
                setOffset(0);
              }}
            >
              <IconClose size={12} />
            </button>
          )}
        </div>
        <div className="inline-row">
          {toolbarExtra}
          {enableExport && (
            <div className="export-menu-wrap">
              <button
                type="button"
                className="btn"
                aria-haspopup="menu"
                aria-expanded={exportOpen}
                onClick={() => setExportOpen((v) => !v)}
              >
                <IconDownload size={14} />
                <span>Export</span>
              </button>
              {exportOpen && (
                <div className="export-menu" role="menu">
                  <button type="button" role="menuitem" onClick={() => void handleExport('csv')}>
                    <span>Download CSV</span>
                  </button>
                  <button type="button" role="menuitem" onClick={() => void handleExport('json')}>
                    <span>Download JSON</span>
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {(filters.length > 0 || showTimeRange || hasActiveFilters) && (
        <div className="filter-bar">
          {filters.map((f) =>
            f.type === 'select' ? (
              <select
                key={f.key}
                className="select"
                aria-label={f.label}
                value={filterValues[f.key] || ''}
                onChange={(e) => {
                  const v = e.target.value;
                  setFilterValues((prev) => ({ ...prev, [f.key]: v }));
                  setOffset(0);
                }}
              >
                <option value="">{f.label}: All</option>
                {(f.options || []).map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            ) : (
              <input
                key={f.key}
                type={f.type}
                className="input"
                aria-label={f.label}
                value={filterValues[f.key] || ''}
                placeholder={f.placeholder || f.label}
                onChange={(e) => {
                  const v = e.target.value;
                  setFilterValues((prev) => ({ ...prev, [f.key]: v }));
                  setOffset(0);
                }}
              />
            ),
          )}

          {showTimeRange && (
            <div className="time-presets" role="group" aria-label="Time range">
              {TIME_PRESETS.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className={timePreset === p.id ? 'preset-btn active' : 'preset-btn'}
                  onClick={() => {
                    setTimePreset(p.id);
                    setOffset(0);
                  }}
                >
                  {p.label}
                </button>
              ))}
            </div>
          )}

          {showTimeRange && timePreset === 'custom' && (
            <div className="inline-row">
              <input
                type="datetime-local"
                className="input"
                aria-label="Since timestamp"
                value={customSince}
                onChange={(e) => {
                  setCustomSince(e.target.value);
                  setOffset(0);
                }}
              />
              <input
                type="datetime-local"
                className="input"
                aria-label="Until timestamp"
                value={customUntil}
                onChange={(e) => {
                  setCustomUntil(e.target.value);
                  setOffset(0);
                }}
              />
            </div>
          )}

          {hasActiveFilters && (
            <button type="button" className="btn btn-sm btn-ghost" onClick={resetFilters}>
              Reset filters
            </button>
          )}
        </div>
      )}

      {error ? (
        <ErrorBanner error={error} principalId={identity?.principal_id} onRetry={triggerRefresh} />
      ) : (
        <div className="table-card">
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  {columns.map((col) => {
                    const sortIdx = sorts.findIndex((s) => s.field === col.key);
                    const activeSort = sortIdx >= 0 ? sorts[sortIdx] : null;
                    return (
                      <th key={col.key} scope="col">
                        {col.sortable ? (
                          <button
                            type="button"
                            className="sort-btn"
                            title="Click to sort; Shift+Click to add secondary sort"
                            onClick={(e) => handleSortClick(col.key, e.shiftKey)}
                          >
                            <span>{col.label}</span>
                            {activeSort && (
                              <span className="sort-pill" data-testid={`sort-pill-${col.key}`}>
                                {`${sortIdx + 1} ${activeSort.dir === 'desc' ? '↓' : '↑'}`}
                              </span>
                            )}
                          </button>
                        ) : (
                          col.label
                        )}
                      </th>
                    );
                  })}
                </tr>
              </thead>
              <tbody>
                {loading &&
                  Array.from({ length: 5 }).map((_, idx) => (
                    <tr key={`skeleton-${idx}`}>
                      {columns.map((col) => (
                        <td key={col.key}>
                          <div className="skeleton-row" />
                        </td>
                      ))}
                    </tr>
                  ))}
                {!loading && rows.length === 0 && (
                  <tr>
                    <td colSpan={columns.length}>
                      <div className="empty-state">
                        <div className="empty-state-title">{emptyTitle}</div>
                        <div>{emptyDescription}</div>
                        {hasActiveFilters && (
                          <button type="button" className="btn btn-sm" onClick={resetFilters}>
                            Clear filters
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                )}
                {!loading &&
                  rows.map((row, idx) => {
                    const key = rowKey(row, idx);
                    const isSelected = idx === selectedIndex;
                    return (
                      <tr
                        key={key}
                        className={[renderDrawer ? 'clickable' : '', isSelected ? 'selected' : '']
                          .filter(Boolean)
                          .join(' ')}
                        onClick={() => {
                          setSelectedIndex(idx);
                          if (renderDrawer) setDrawerRow(row);
                        }}
                      >
                        {columns.map((col) => (
                          <td key={col.key} className={col.mono ? 'mono' : undefined}>
                            {col.render ? col.render(row) : String(row[col.key] ?? '—')}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
              </tbody>
            </table>
          </div>
          <div className="pagination-bar">
            <span className="mono">
              Showing {startRow}–{endRow} of {total}
            </span>
            <div className="pagination-controls">
              <label className="inline-row">
                <span>Rows</span>
                <select
                  className="select"
                  aria-label="Rows per page"
                  value={limit}
                  onChange={(e) => {
                    setLimit(Number(e.target.value));
                    setOffset(0);
                  }}
                >
                  {[25, 50, 100, 250].map((n) => (
                    <option key={n} value={n}>
                      {n}
                    </option>
                  ))}
                </select>
              </label>
              <button type="button" className="btn btn-sm" disabled={!canPrev} onClick={() => setOffset(0)}>
                First
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canPrev}
                onClick={() => setOffset(Math.max(0, offset - limit))}
              >
                Previous
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canNext}
                onClick={() => setOffset(offset + limit)}
              >
                Next
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canNext}
                onClick={() => setOffset(Math.max(0, Math.floor((total - 1) / limit) * limit))}
              >
                Last
              </button>
            </div>
          </div>
        </div>
      )}

      {drawerRow && renderDrawer && (
        <div
          className="drawer-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget) setDrawerRow(null);
          }}
        >
          <aside
            ref={drawerRef}
            className="drawer"
            role="dialog"
            aria-modal="true"
            aria-label="Record details"
            tabIndex={-1}
          >
            <div className="drawer-header">
              <h2 className="drawer-title">Record Details</h2>
              <button
                type="button"
                className="btn btn-ghost btn-icon"
                aria-label="Close detail drawer"
                onClick={() => setDrawerRow(null)}
              >
                <IconClose size={16} />
              </button>
            </div>
            <div className="drawer-body">
              {renderDrawer(drawerRow, () => setDrawerRow(null), triggerRefresh)}
            </div>
          </aside>
        </div>
      )}
    </div>
  );
}
