import React, { Suspense, lazy, useCallback, useEffect, useState } from 'react';
import type { WorkspaceId } from './api/types';
import { AppShell, WORKSPACE_NAV } from './components/AppShell';
import { CommandPalette } from './components/CommandPalette';
import { AuthGate, useAuth } from './state/auth';
import { applyTheme, readStoredTheme } from './state/theme';
import type { ThemeMode } from './state/theme';

const OverviewWorkspace = lazy(() => import('./workspaces/OverviewWorkspace'));
const MemoriesWorkspace = lazy(() => import('./workspaces/MemoriesWorkspace'));
const KnowledgeWorkspace = lazy(() => import('./workspaces/KnowledgeWorkspace'));
const ComplianceWorkspace = lazy(() => import('./workspaces/ComplianceWorkspace'));
const AuditWorkspace = lazy(() => import('./workspaces/AuditWorkspace'));
const OperationsWorkspace = lazy(() => import('./workspaces/OperationsWorkspace'));
const SystemWorkspace = lazy(() => import('./workspaces/SystemWorkspace'));

const VALID_WORKSPACES = new Set<WorkspaceId>(WORKSPACE_NAV.map((w) => w.id));

function readInitialWorkspace(): WorkspaceId {
  const sp = new URLSearchParams(window.location.search);
  const ws = sp.get('ws') as WorkspaceId | null;
  if (ws && VALID_WORKSPACES.has(ws)) return ws;
  return 'overview';
}

function AuthenticatedApp() {
  const { identity, authEpoch } = useAuth();
  const [activeWorkspace, setActiveWorkspace] = useState<WorkspaceId>(readInitialWorkspace);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const [healthState, setHealthState] = useState<'ok' | 'warn' | 'fail'>('ok');
  const [themeMode, setThemeMode] = useState<ThemeMode>(readStoredTheme);

  useEffect(() => {
    applyTheme(themeMode);
  }, [themeMode]);

  const navigate = useCallback((ws: WorkspaceId) => {
    setActiveWorkspace(ws);
    const url = new URL(window.location.href);
    url.search = '';
    url.searchParams.set('ws', ws);
    window.history.replaceState({}, '', url.toString());
  }, []);

  const refresh = useCallback(() => {
    setRefreshToken((n) => n + 1);
    setLastUpdated(new Date().toISOString().slice(11, 19) + 'Z');
  }, []);

  const cycleTheme = useCallback(() => {
    setThemeMode((curr) => (curr === 'system' ? 'light' : curr === 'light' ? 'dark' : 'system'));
  }, []);

  useEffect(() => {
    const ctrl = new AbortController();
    fetch('/readyz', { credentials: 'same-origin', signal: ctrl.signal })
      .then((res) => {
        if (ctrl.signal.aborted) return;
        setHealthState(res.ok ? 'ok' : res.status === 503 ? 'warn' : 'fail');
        setLastUpdated(new Date().toISOString().slice(11, 19) + 'Z');
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setHealthState('fail');
      });
    return () => ctrl.abort();
  }, [refreshToken, authEpoch]);

  // Keying workspace subtree by identity + authEpoch guarantees zero stale cross-tenant state.
  const identityKey = `${authEpoch}|${identity?.principal_id || ''}|${identity?.tenant_id || ''}`;

  const renderWorkspace = (): React.ReactNode => {
    switch (activeWorkspace) {
      case 'overview':
        return <OverviewWorkspace key={identityKey} refreshToken={refreshToken} onNavigate={navigate} />;
      case 'memories':
        return <MemoriesWorkspace key={identityKey} refreshToken={refreshToken} />;
      case 'knowledge':
        return <KnowledgeWorkspace key={identityKey} refreshToken={refreshToken} />;
      case 'compliance':
        return <ComplianceWorkspace key={identityKey} refreshToken={refreshToken} />;
      case 'audit':
        return <AuditWorkspace key={identityKey} refreshToken={refreshToken} />;
      case 'operations':
        return <OperationsWorkspace key={identityKey} refreshToken={refreshToken} />;
      case 'system':
        return <SystemWorkspace key={identityKey} refreshToken={refreshToken} />;
    }
  };

  return (
    <AppShell
      activeWorkspace={activeWorkspace}
      onNavigate={navigate}
      onOpenPalette={() => setPaletteOpen(true)}
      onRefresh={refresh}
      lastUpdated={lastUpdated}
      healthState={healthState}
      themeMode={themeMode}
      onCycleTheme={cycleTheme}
    >
      <Suspense fallback={<div className="panel">Loading workspace…</div>}>
        {renderWorkspace()}
      </Suspense>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onNavigate={navigate}
        onRefresh={refresh}
        onToggleTheme={cycleTheme}
      />
    </AppShell>
  );
}

export function App() {
  return (
    <AuthGate>
      <AuthenticatedApp />
    </AuthGate>
  );
}

export default App;
