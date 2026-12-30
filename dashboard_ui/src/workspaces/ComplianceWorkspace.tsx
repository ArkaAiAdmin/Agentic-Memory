import { useEffect, useState } from 'react';
import { apiDownload, apiRequest, buildQueryString, formatTimestamp, isAbortError } from '../api/client';
import type {
  AclRule,
  CompliancePosture,
  GdprHold,
  GdprRequestRow,
  GdprSubject,
  PaginatedResponse,
  RbacBinding,
  RbacPrincipal,
  RbacRole,
} from '../api/types';
import { ConfirmModal } from '../components/ConfirmModal';
import { ErrorBanner } from '../components/ErrorBanner';
import { StatusBadge } from '../components/StatusBadge';
import { useAuth } from '../state/auth';
import { queryCache } from '../state/cache';

type ComplianceTab = 'posture' | 'gdpr' | 'rbac' | 'drift' | 'evidence';

export default function ComplianceWorkspace({ refreshToken }: { refreshToken: number }) {
  const { identity, authEpoch } = useAuth();
  const [tab, setTab] = useState<ComplianceTab>('posture');
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [localRefresh, setLocalRefresh] = useState(0);

  // Posture
  const [posture, setPosture] = useState<CompliancePosture | null>(null);

  // GDPR
  const [subjects, setSubjects] = useState<GdprSubject[]>([]);
  const [holds, setHolds] = useState<GdprHold[]>([]);
  const [requests, setRequests] = useState<GdprRequestRow[]>([]);
  const [holdSubject, setHoldSubject] = useState('');
  const [holdReason, setHoldReason] = useState('');
  const [releaseHoldTarget, setReleaseHoldTarget] = useState<string | null>(null);
  const [releaseHoldBusy, setReleaseHoldBusy] = useState(false);
  const [eraseTarget, setEraseTarget] = useState<string | null>(null);
  const [eraseBusy, setEraseBusy] = useState(false);
  const [receipt, setReceipt] = useState<Record<string, unknown> | null>(null);
  const [verifyResult, setVerifyResult] = useState<string | null>(null);

  // RBAC & ACL
  const [principals, setPrincipals] = useState<RbacPrincipal[]>([]);
  const [roles, setRoles] = useState<RbacRole[]>([]);
  const [bindings, setBindings] = useState<RbacBinding[]>([]);
  const [matrix, setMatrix] = useState<Record<string, unknown> | null>(null);
  const [aclRules, setAclRules] = useState<AclRule[]>([]);
  const [revokeTarget, setRevokeTarget] = useState<RbacBinding | null>(null);
  const [revokeBusy, setRevokeBusy] = useState(false);
  const [newRoleId, setNewRoleId] = useState('');
  const [newRoleName, setNewRoleName] = useState('');
  const [newRoleDesc, setNewRoleDesc] = useState('');
  const [roleBusy, setRoleBusy] = useState(false);
  const [grantPrincipal, setGrantPrincipal] = useState('');
  const [grantRole, setGrantRole] = useState('');
  const [grantBusy, setGrantBusy] = useState(false);

  // Drift & Policy Hash
  const [drift, setDrift] = useState<Record<string, unknown> | null>(null);
  const [policyHash, setPolicyHash] = useState<Record<string, unknown> | null>(null);

  // Evidence pack
  const [createCheckpoint, setCreateCheckpoint] = useState(true);
  const [packBusy, setPackBusy] = useState(false);

  useEffect(() => {
    return queryCache.onReset(() => {
      setPosture(null);
      setSubjects([]);
      setHolds([]);
      setRequests([]);
      setPrincipals([]);
      setRoles([]);
      setBindings([]);
      setMatrix(null);
      setAclRules([]);
      setDrift(null);
      setPolicyHash(null);
      setReleaseHoldTarget(null);
      setEraseTarget(null);
      setRevokeTarget(null);
      setNewRoleId('');
      setNewRoleName('');
      setNewRoleDesc('');
      setGrantPrincipal('');
      setGrantRole('');
      setReceipt(null);
      setVerifyResult(null);
      setNotice(null);
      setError(null);
    });
  }, []);

  useEffect(() => {
    if (!identity) return;
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);

    if (tab === 'posture') {
      apiRequest<CompliancePosture>('/api/v1/compliance/posture', { signal: ctrl.signal })
        .then((res) => { if (!ctrl.signal.aborted) setPosture(res); })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'gdpr') {
      Promise.all([
        apiRequest<PaginatedResponse<GdprSubject> | GdprSubject[]>('/api/v1/compliance/gdpr/subjects?limit=50', { signal: ctrl.signal }),
        apiRequest<{ holds?: GdprHold[]; items?: GdprHold[] } | GdprHold[]>('/api/v1/compliance/gdpr/holds?limit=50', { signal: ctrl.signal }),
        apiRequest<{ requests?: GdprRequestRow[]; items?: GdprRequestRow[] } | GdprRequestRow[]>('/api/v1/compliance/gdpr/requests?limit=50', { signal: ctrl.signal }),
      ])
        .then(([sRes, hRes, rRes]) => {
          if (ctrl.signal.aborted) return;
          setSubjects(Array.isArray(sRes) ? sRes : sRes.items || []);
          setHolds(Array.isArray(hRes) ? hRes : hRes.holds ?? hRes.items ?? []);
          setRequests(Array.isArray(rRes) ? rRes : rRes.requests ?? rRes.items ?? []);
        })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'rbac') {
      Promise.all([
        apiRequest<PaginatedResponse<RbacPrincipal> | RbacPrincipal[]>('/api/v1/rbac/principals?limit=50', { signal: ctrl.signal }),
        apiRequest<PaginatedResponse<RbacRole> | RbacRole[]>('/api/v1/rbac/roles?limit=50', { signal: ctrl.signal }),
        apiRequest<PaginatedResponse<RbacBinding> | RbacBinding[]>('/api/v1/rbac/bindings?limit=100', { signal: ctrl.signal }),
        apiRequest<Record<string, unknown>>('/api/v1/rbac/matrix', { signal: ctrl.signal }),
        apiRequest<PaginatedResponse<AclRule> | AclRule[]>('/api/v1/acl/rules?limit=100', { signal: ctrl.signal }),
      ])
        .then(([pRes, rRes, bRes, mRes, aRes]) => {
          if (ctrl.signal.aborted) return;
          setPrincipals(Array.isArray(pRes) ? pRes : pRes.items || []);
          setRoles(Array.isArray(rRes) ? rRes : rRes.items || []);
          setBindings(Array.isArray(bRes) ? bRes : bRes.items || []);
          setMatrix(mRes);
          setAclRules(Array.isArray(aRes) ? aRes : aRes.items || []);
        })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else if (tab === 'drift') {
      Promise.all([
        apiRequest<Record<string, unknown>>('/api/v1/compliance/drift', { signal: ctrl.signal }),
        apiRequest<Record<string, unknown>>('/api/v1/compliance/policy-hash', { signal: ctrl.signal }),
      ])
        .then(([dRes, pRes]) => {
          if (ctrl.signal.aborted) return;
          setDrift(dRes);
          setPolicyHash(pRes);
        })
        .catch((err) => { if (!isAbortError(err) && !ctrl.signal.aborted) setError(err); })
        .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    } else {
      setLoading(false);
    }

    return () => ctrl.abort();
  }, [tab, identity, authEpoch, refreshToken, localRefresh]);

  const handleDsarExport = async (sub: string) => {
    setError(null);
    try {
      await apiDownload(
        `/api/v1/compliance/gdpr/export?data_subject_sub=${encodeURIComponent(sub)}&format=json`,
        `dsar-${sub}.json`,
      );
      setNotice(`Exported DSAR bundle for ${sub}.`);
    } catch (err) {
      setError(err);
    }
  };

  const handleEraseConfirm = async () => {
    if (!eraseTarget) return;
    setEraseBusy(true);
    setError(null);
    try {
      const res = await apiRequest<Record<string, unknown>>('/api/v1/compliance/gdpr/erase', {
        method: 'POST',
        body: { data_subject_sub: eraseTarget, confirm: true, reason: 'operator_art17_erasure' },
      });
      setReceipt(res);
      setEraseTarget(null);
      setVerifyResult(null);
      setNotice(`GDPR Art. 17 erasure executed for ${eraseTarget}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setEraseBusy(false);
    }
  };

  const handleVerifyCert = async (certPayload: Record<string, unknown>) => {
    setError(null);
    try {
      const res = await apiRequest<{ valid?: boolean; status?: string }>('/api/v1/compliance/gdpr/verify', {
        method: 'POST',
        body: { certificate: certPayload.certificate ?? certPayload },
      });
      setVerifyResult(res.valid ? 'Signature Valid' : `Verification: ${res.status || 'invalid'}`);
    } catch (err) {
      setError(err);
    }
  };

  const handleCreateHold = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!holdSubject.trim()) return;
    setError(null);
    try {
      await apiRequest('/api/v1/compliance/gdpr/holds', {
        method: 'POST',
        body: { data_subject_sub: holdSubject.trim(), reason: holdReason.trim() || 'legal_hold' },
      });
      setHoldSubject('');
      setHoldReason('');
      setNotice('Legal hold placed.');
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    }
  };

  const handleReleaseHoldConfirm = async () => {
    if (!releaseHoldTarget) return;
    setReleaseHoldBusy(true);
    setError(null);
    try {
      await apiRequest(`/api/v1/compliance/gdpr/holds/${encodeURIComponent(releaseHoldTarget)}`, {
        method: 'DELETE',
      });
      setNotice(`Released legal hold ${releaseHoldTarget}.`);
      setReleaseHoldTarget(null);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setReleaseHoldBusy(false);
    }
  };

  const handleCreateRole = async (e: React.FormEvent) => {
    e.preventDefault();
    const id = newRoleId.trim();
    if (!id) {
      setError(new Error('Role ID is required.'));
      return;
    }
    const name = newRoleName.trim() || id;
    setRoleBusy(true);
    setNotice(null);
    setError(null);
    try {
      await apiRequest('/api/v1/rbac/roles', {
        method: 'POST',
        body: {
          id,
          name,
          description: newRoleDesc.trim() || undefined,
          tenant_id: identity?.tenant_id || undefined,
        },
      });
      setNewRoleId('');
      setNewRoleName('');
      setNewRoleDesc('');
      setNotice(`Created role ${id}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setRoleBusy(false);
    }
  };

  const handleGrantBinding = async (e: React.FormEvent) => {
    e.preventDefault();
    const principalId = grantPrincipal.trim();
    const roleId = grantRole.trim();
    if (!principalId || !roleId) {
      setError(new Error('Select both a principal and a role to grant.'));
      return;
    }
    setGrantBusy(true);
    setNotice(null);
    setError(null);
    try {
      await apiRequest('/api/v1/rbac/bindings', {
        method: 'POST',
        body: {
          principal_id: principalId,
          role_id: roleId,
        },
      });
      setGrantPrincipal('');
      setGrantRole('');
      setNotice(`Granted ${roleId} to ${principalId}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setGrantBusy(false);
    }
  };

  const handleRevokeConfirm = async () => {
    if (!revokeTarget) return;
    setRevokeBusy(true);
    setNotice(null);
    setError(null);
    try {
      const qs = buildQueryString({
        principal_id: revokeTarget.principal_id,
        role_id: revokeTarget.role_id,
      });
      await apiRequest(`/api/v1/rbac/bindings${qs}`, {
        method: 'DELETE',
      });
      setRevokeTarget(null);
      setNotice(`Revoked ${revokeTarget.role_id} from ${revokeTarget.principal_id}.`);
      setLocalRefresh((n) => n + 1);
    } catch (err) {
      setError(err);
    } finally {
      setRevokeBusy(false);
    }
  };

  const handleDownloadEvidencePack = async (e: React.FormEvent) => {
    e.preventDefault();
    setPackBusy(true);
    setError(null);
    try {
      await apiDownload('/api/v1/compliance/evidence-pack', 'evidence-pack.json', {
        method: 'POST',
        body: { create_checkpoint: createCheckpoint },
      });
      setNotice('Signed JSON evidence bundle download started.');
    } catch (err) {
      setError(err);
    } finally {
      setPackBusy(false);
    }
  };

  return (
    <>
      <div className="workspace-header">
        <div>
          <h1 className="workspace-title">Compliance</h1>
          <p className="workspace-subtitle">
            SOC 2 posture controls, GDPR Art. 15/17/18/20 hub, RBAC matrix & ACL overrides, drift/policy hash, and signed evidence packs.
          </p>
        </div>
      </div>

      <div className="subtabs" role="tablist" aria-label="Compliance views">
        <button type="button" role="tab" aria-selected={tab === 'posture'} className="subtab" onClick={() => setTab('posture')}>Posture & SOC 2</button>
        <button type="button" role="tab" aria-selected={tab === 'gdpr'} className="subtab" onClick={() => setTab('gdpr')}>GDPR Hub</button>
        <button type="button" role="tab" aria-selected={tab === 'rbac'} className="subtab" onClick={() => setTab('rbac')}>Access Control</button>
        <button type="button" role="tab" aria-selected={tab === 'drift'} className="subtab" onClick={() => setTab('drift')}>Drift & Policy Hash</button>
        <button type="button" role="tab" aria-selected={tab === 'evidence'} className="subtab" onClick={() => setTab('evidence')}>Evidence Pack</button>
      </div>

      {error ? <ErrorBanner error={error} principalId={identity?.principal_id} /> : null}
      {notice && (
        <div className="banner banner-ok" role="status">
          <span>{notice}</span>
          <button type="button" className="btn btn-sm btn-ghost" onClick={() => setNotice(null)}>Dismiss</button>
        </div>
      )}

      {tab === 'posture' && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">SOC 2 & Security Controls</h2>
            {posture?.overall_status && <StatusBadge label={posture.overall_status} />}
          </div>
          {loading && <p className="workspace-subtitle">Evaluating live compliance controls…</p>}
          {!loading && posture && (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Control</th><th>Framework</th><th>Status</th><th>Detail</th></tr>
                </thead>
                <tbody>
                  {(posture.controls || []).length === 0 && (
                    <tr><td colSpan={4} className="workspace-subtitle">No individual controls returned.</td></tr>
                  )}
                  {(posture.controls || []).map((c, idx) => (
                    <tr key={`${c.id || c.name || idx}`}>
                      <td className="mono">{c.name || c.control || c.id || 'control'}</td>
                      <td>{c.framework || 'SOC 2'}</td>
                      <td><StatusBadge label={c.status || 'unknown'} /></td>
                      <td>{c.detail || c.message || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === 'gdpr' && (
        <div className="explorer">
          {receipt && (
            <section className="panel" aria-label="Signed deletion certificate receipt">
              <div className="panel-header">
                <h2 className="panel-title">Signed Deletion Certificate Receipt</h2>
                <div className="inline-row">
                  {verifyResult && <StatusBadge label={verifyResult} tone={verifyResult.includes('Valid') ? 'ok' : 'fail'} />}
                  <button type="button" className="btn btn-sm btn-primary" onClick={() => void handleVerifyCert(receipt)}>
                    Verify Signature
                  </button>
                </div>
              </div>
              <pre className="code-block">{JSON.stringify(receipt, null, 2)}</pre>
            </section>
          )}

          <section className="panel">
            <h2 className="panel-title">Data Subjects ({subjects.length})</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Subject</th><th>Memories</th><th>KG Facts</th><th>Legal Hold</th><th>Actions</th></tr>
                </thead>
                <tbody>
                  {subjects.length === 0 && (
                    <tr><td colSpan={5} className="workspace-subtitle">{loading ? 'Loading subjects…' : 'No tracked data subjects.'}</td></tr>
                  )}
                  {subjects.map((s, idx) => {
                    const sub = s.data_subject_sub || s.subject_hash || `subject-${idx}`;
                    return (
                      <tr key={sub}>
                        <td className="mono">{sub}</td>
                        <td className="mono">{s.memories ?? s.memories_count ?? 0}</td>
                        <td className="mono">{s.kg_facts ?? s.kg_facts_count ?? 0}</td>
                        <td>{s.legal_hold_active ? <StatusBadge label="Held" tone="warn" /> : <StatusBadge label="Clear" tone="ok" />}</td>
                        <td>
                          <div className="inline-row">
                            {s.data_subject_sub && (
                              <>
                                <button type="button" className="btn btn-sm" onClick={() => void handleDsarExport(s.data_subject_sub!)}>
                                  DSAR Export
                                </button>
                                <button type="button" className="btn btn-danger btn-sm" onClick={() => setEraseTarget(s.data_subject_sub!)}>
                                  Art. 17 Erase
                                </button>
                              </>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section className="panel">
            <h2 className="panel-title">Legal Holds ({holds.length})</h2>
            <form className="inline-row" onSubmit={handleCreateHold}>
              <input className="input mono" placeholder="Subject ID" value={holdSubject} onChange={(e) => setHoldSubject(e.target.value)} aria-label="Legal hold subject" />
              <input className="input" placeholder="Reason" value={holdReason} onChange={(e) => setHoldReason(e.target.value)} aria-label="Legal hold reason" />
              <button type="submit" className="btn btn-primary btn-sm">Place Hold</button>
            </form>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Hold ID</th><th>Subject</th><th>Reason</th><th>Status</th><th>Action</th></tr>
                </thead>
                <tbody>
                  {holds.length === 0 && (
                    <tr><td colSpan={5} className="workspace-subtitle">No active legal holds.</td></tr>
                  )}
                  {holds.map((h, idx) => {
                    const hid = String(h.id || h.hold_id || idx);
                    return (
                      <tr key={hid}>
                        <td className="mono">{hid}</td>
                        <td className="mono">{h.data_subject_sub || h.data_subject_hash || '—'}</td>
                        <td>{h.reason || '—'}</td>
                        <td><StatusBadge label={h.status || 'active'} /></td>
                        <td>
                          <button type="button" className="btn btn-danger btn-sm" onClick={() => setReleaseHoldTarget(hid)}>
                            Release
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section className="panel">
            <h2 className="panel-title">GDPR Request Ledger ({requests.length})</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr><th>Request ID</th><th>Type</th><th>Status</th><th>Subject Hash</th><th>Requested</th><th>Action</th></tr>
                </thead>
                <tbody>
                  {requests.length === 0 && (
                    <tr><td colSpan={6} className="workspace-subtitle">No GDPR requests recorded.</td></tr>
                  )}
                  {requests.map((r, idx) => (
                    <tr key={r.request_id || r.id || idx}>
                      <td className="mono">{r.request_id || r.id || '—'}</td>
                      <td className="mono">{r.request_type || '—'}</td>
                      <td><StatusBadge label={r.status || 'unknown'} /></td>
                      <td className="mono">{r.data_subject_hash ? r.data_subject_hash.slice(0, 16) : '—'}</td>
                      <td className="mono">{formatTimestamp(r.requested_at)}</td>
                      <td>
                        {r.certificate && (
                          <button type="button" className="btn btn-sm" onClick={() => void handleVerifyCert(r.certificate!)}>
                            Verify Signature
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      )}

      {tab === 'rbac' && (
        <div className="explorer">
          <div className="split-grid">
            <section className="panel">
              <h2 className="panel-title">Principals ({principals.length})</h2>
              <div className="table-scroll">
                <table className="data-table">
                  <thead><tr><th>Principal</th><th>Kind</th><th>Tenant</th></tr></thead>
                  <tbody>
                    {principals.map((p, idx) => (
                      <tr key={p.id || p.principal_id || idx}>
                        <td className="mono">{p.principal_id || p.id}</td>
                        <td>{p.kind || 'user'}</td>
                        <td className="mono">{p.tenant_id || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
            <section className="panel">
              <h2 className="panel-title">Roles ({roles.length})</h2>
              <form className="inline-row" onSubmit={handleCreateRole} aria-label="Create role">
                <input
                  className="input mono"
                  placeholder="role_id"
                  aria-label="New role ID"
                  value={newRoleId}
                  onChange={(e) => setNewRoleId(e.target.value)}
                />
                <input
                  className="input"
                  placeholder="Role name (e.g. e2e:auditor)"
                  aria-label="New role name"
                  value={newRoleName}
                  onChange={(e) => setNewRoleName(e.target.value)}
                />
                <input
                  className="input"
                  placeholder="Description (optional)"
                  aria-label="New role description"
                  value={newRoleDesc}
                  onChange={(e) => setNewRoleDesc(e.target.value)}
                />
                <button type="submit" className="btn btn-primary btn-sm" disabled={roleBusy}>
                  {roleBusy ? 'Creating…' : 'Create Role'}
                </button>
              </form>
              <div className="table-scroll">
                <table className="data-table">
                  <thead><tr><th>Role</th><th>Description</th></tr></thead>
                  <tbody>
                    {roles.map((r, idx) => (
                      <tr key={r.id || r.role_id || idx}>
                        <td className="mono">{r.role_id || r.name || r.id}</td>
                        <td>{r.description || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </div>

          <section className="panel">
            <h2 className="panel-title">Role Bindings ({bindings.length})</h2>
            <form className="inline-row" onSubmit={handleGrantBinding} aria-label="Grant role binding">
              <select
                className="select"
                aria-label="Grant principal"
                value={grantPrincipal}
                onChange={(e) => setGrantPrincipal(e.target.value)}
              >
                <option value="">Select principal…</option>
                {principals
                  .map((p) => p.principal_id || p.id || '')
                  .filter((pid): pid is string => Boolean(pid.trim()))
                  .map((pid) => (
                    <option key={pid} value={pid}>
                      {pid}
                    </option>
                  ))}
              </select>
              <select
                className="select"
                aria-label="Grant role"
                value={grantRole}
                onChange={(e) => setGrantRole(e.target.value)}
              >
                <option value="">Select role…</option>
                {roles
                  .map((r) => ({ rid: r.id || r.role_id || r.name || '', name: r.name || '' }))
                  .filter((item) => Boolean(item.rid.trim()))
                  .map(({ rid, name }) => (
                    <option key={rid} value={rid}>
                      {name && name !== rid ? `${name} (${rid})` : rid}
                    </option>
                  ))}
              </select>
              <button type="submit" className="btn btn-primary btn-sm" disabled={grantBusy}>
                {grantBusy ? 'Granting…' : 'Grant Binding'}
              </button>
            </form>
            <div className="table-scroll">
              <table className="data-table">
                <thead><tr><th>Principal</th><th>Role</th><th>Tenant</th><th>Granted</th><th>Action</th></tr></thead>
                <tbody>
                  {bindings.map((b, idx) => (
                    <tr key={`${b.principal_id}-${b.role_id}-${idx}`}>
                      <td className="mono">{b.principal_id}</td>
                      <td className="mono">{b.role_id}</td>
                      <td className="mono">{b.tenant_id || identity?.tenant_id}</td>
                      <td className="mono">{formatTimestamp(b.granted_at)}</td>
                      <td>
                        <button type="button" className="btn btn-danger btn-sm" onClick={() => setRevokeTarget(b)}>
                          Revoke
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="panel">
            <h2 className="panel-title">ACL Overrides ({aclRules.length})</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead><tr><th>Principal</th><th>Resource</th><th>Action</th><th>Effect</th></tr></thead>
                <tbody>
                  {aclRules.length === 0 && (
                    <tr><td colSpan={4} className="workspace-subtitle">No ACL overrides defined.</td></tr>
                  )}
                  {aclRules.map((a, idx) => (
                    <tr key={a.id || idx}>
                      <td className="mono">{a.principal_id || '—'}</td>
                      <td className="mono">{a.resource_id || '—'}</td>
                      <td className="mono">{a.action || '—'}</td>
                      <td><StatusBadge label={a.effect || 'allow'} tone={a.effect === 'deny' ? 'fail' : 'ok'} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          {matrix && (
            <section className="panel">
              <h2 className="panel-title">Effective Policy Matrix</h2>
              <pre className="code-block">{JSON.stringify(matrix, null, 2)}</pre>
            </section>
          )}
        </div>
      )}

      {tab === 'drift' && (
        <div className="split-grid">
          <section className="panel">
            <h2 className="panel-title">Config Drift Report</h2>
            <pre className="code-block">{loading ? 'Loading…' : JSON.stringify(drift, null, 2)}</pre>
          </section>
          <section className="panel">
            <h2 className="panel-title">Fleet Policy Hash</h2>
            <pre className="code-block">{loading ? 'Loading…' : JSON.stringify(policyHash, null, 2)}</pre>
          </section>
        </div>
      )}

      {tab === 'evidence' && (
        <section className="panel">
          <h2 className="panel-title">Auditor Evidence Pack (.json)</h2>
          <p className="workspace-subtitle">
            Generates and downloads a signed JSON evidence bundle containing manifest, signature, RBAC snapshot, audit chain proof, GDPR ledger, policy hash, and backup validation status.
          </p>
          <form className="inline-row" onSubmit={handleDownloadEvidencePack}>
            <label className="inline-row">
              <input
                type="checkbox"
                checked={createCheckpoint}
                onChange={(e) => setCreateCheckpoint(e.target.checked)}
              />
              <span>Create checkpoint (requires ops:admin)</span>
            </label>
            <button type="submit" className="btn btn-primary" disabled={packBusy}>
              {packBusy ? 'Building Bundle…' : 'Download Signed Evidence Bundle'}
            </button>
          </form>
        </section>
      )}

      <ConfirmModal
        open={Boolean(releaseHoldTarget)}
        targetId={releaseHoldTarget || ''}
        tenantId={identity?.tenant_id || ''}
        action="release_legal_hold"
        title="Release GDPR Legal Hold"
        description="Releasing this legal hold unblocks GDPR Article 17 erasure for the associated data subject."
        confirmPhrase={releaseHoldTarget ? `RELEASE ${releaseHoldTarget}` : ''}
        confirmLabel="Release Hold"
        busy={releaseHoldBusy}
        onConfirm={handleReleaseHoldConfirm}
        onClose={() => setReleaseHoldTarget(null)}
      />

      <ConfirmModal
        open={Boolean(eraseTarget)}
        targetId={eraseTarget || ''}
        tenantId={identity?.tenant_id || ''}
        action="gdpr_art17_erase"
        title="GDPR Article 17 Erasure"
        description="Permanently erases all records belonging to this data subject across memories, KG, and beliefs (blocked if an active legal hold applies)."
        confirmPhrase={eraseTarget ? `ERASE ${eraseTarget}` : ''}
        confirmLabel="Execute Erasure"
        busy={eraseBusy}
        onConfirm={handleEraseConfirm}
        onClose={() => setEraseTarget(null)}
      />

      <ConfirmModal
        open={Boolean(revokeTarget)}
        targetId={revokeTarget ? `${revokeTarget.principal_id}:${revokeTarget.role_id}` : ''}
        tenantId={revokeTarget?.tenant_id || identity?.tenant_id || ''}
        action="rbac_revoke_binding"
        title="Revoke Role Binding"
        description="Immediately removes this RBAC role assignment from the selected principal."
        confirmPhrase={revokeTarget ? `REVOKE ${revokeTarget.principal_id}:${revokeTarget.role_id}` : ''}
        confirmLabel="Revoke Binding"
        busy={revokeBusy}
        onConfirm={handleRevokeConfirm}
        onClose={() => setRevokeTarget(null)}
      />
    </>
  );
}
