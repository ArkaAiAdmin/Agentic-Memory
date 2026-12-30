import React, { useEffect, useRef, useState } from 'react';
import type { WorkspaceId } from '../api/types';
import { useAuth } from '../state/auth';
import type { ThemeMode } from '../state/theme';
import {
  IconAudit,
  IconChevronLeft,
  IconChevronRight,
  IconClose,
  IconCompliance,
  IconHelp,
  IconKnowledge,
  IconLogout,
  IconMemories,
  IconMenu,
  IconMoon,
  IconOperations,
  IconOverview,
  IconRefresh,
  IconSearch,
  IconSun,
  IconSystem,
} from './Icons';

export interface NavItem {
  id: WorkspaceId;
  label: string;
  shortcut: string;
  icon: (props: { size?: number }) => React.ReactElement;
}

export const WORKSPACE_NAV: NavItem[] = [
  { id: 'overview', label: 'Overview', shortcut: '1', icon: IconOverview },
  { id: 'memories', label: 'Memories', shortcut: '2', icon: IconMemories },
  { id: 'knowledge', label: 'Knowledge', shortcut: '3', icon: IconKnowledge },
  { id: 'compliance', label: 'Compliance', shortcut: '4', icon: IconCompliance },
  { id: 'audit', label: 'Audit & SIEM', shortcut: '5', icon: IconAudit },
  { id: 'operations', label: 'Operations', shortcut: '6', icon: IconOperations },
  { id: 'system', label: 'System', shortcut: '7', icon: IconSystem },
];

export function AppShell({
  activeWorkspace,
  onNavigate,
  onOpenPalette,
  onRefresh,
  lastUpdated,
  healthState,
  themeMode,
  onCycleTheme,
  children,
}: {
  activeWorkspace: WorkspaceId;
  onNavigate: (ws: WorkspaceId) => void;
  onOpenPalette: () => void;
  onRefresh: () => void;
  lastUpdated: string | null;
  healthState: 'ok' | 'warn' | 'fail';
  themeMode: ThemeMode;
  onCycleTheme: () => void;
  children: React.ReactNode;
}) {
  const { identity, signOut, switchTenant } = useAuth();
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [tenantInput, setTenantInput] = useState('');
  const helpDialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const dialog = helpDialogRef.current;
    if (!dialog) return;
    if (shortcutsOpen) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') dialog.showModal();
        else dialog.setAttribute('open', '');
      }
    } else if (dialog.open) {
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    }
  }, [shortcutsOpen]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inInput =
        target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT');
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        onOpenPalette();
        return;
      }
      if (inInput || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === '?') {
        e.preventDefault();
        setShortcutsOpen((v) => !v);
      } else if (e.key === 'r') {
        e.preventDefault();
        onRefresh();
      } else if (['1', '2', '3', '4', '5', '6', '7'].includes(e.key)) {
        const idx = Number(e.key) - 1;
        if (WORKSPACE_NAV[idx]) {
          e.preventDefault();
          onNavigate(WORKSPACE_NAV[idx].id);
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onNavigate, onOpenPalette, onRefresh]);

  const healthLabel =
    healthState === 'ok' ? 'Healthy' : healthState === 'warn' ? 'Degraded' : 'Offline';

  return (
    <div className={collapsed ? 'app-shell rail-collapsed' : 'app-shell'}>
      <nav
        className={mobileOpen ? 'nav-rail mobile-open' : 'nav-rail'}
        aria-label="Primary workspaces"
      >
        <div className="rail-brand">
          <div className="rail-brand-title">
            <span className="brand-mark">
              <IconMemories size={16} />
            </span>
            {!collapsed && <span className="rail-brand-text">Agentic Memory</span>}
          </div>
          <button
            type="button"
            className="btn btn-ghost btn-icon"
            aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            onClick={() => setCollapsed((v) => !v)}
          >
            {collapsed ? <IconChevronRight size={15} /> : <IconChevronLeft size={15} />}
          </button>
        </div>

        <div className="rail-nav">
          {WORKSPACE_NAV.map((item) => {
            const Icon = item.icon;
            const current = activeWorkspace === item.id;
            return (
              <button
                key={item.id}
                type="button"
                className="rail-link"
                aria-current={current ? 'page' : undefined}
                title={collapsed ? `${item.label} (${item.shortcut})` : undefined}
                onClick={() => {
                  onNavigate(item.id);
                  setMobileOpen(false);
                }}
              >
                <Icon size={16} />
                {!collapsed && <span className="rail-link-label">{item.label}</span>}
                {!collapsed && <kbd className="kbd">{item.shortcut}</kbd>}
              </button>
            );
          })}
        </div>

        <div className="rail-footer">
          <div className="rail-health">
            <span className={`health-dot ${healthState}`} />
            {!collapsed && <span className="rail-health-label">{healthLabel}</span>}
          </div>
          {!collapsed && identity && (
            <div className="rail-identity">
              <span className="rail-principal" title={identity.principal_id}>
                {identity.principal_id}
              </span>
              <span className="rail-tenant" title={identity.tenant_id}>
                tenant: {identity.tenant_id}
              </span>
            </div>
          )}
          <div className="rail-actions">
            <button
              type="button"
              className="btn btn-sm"
              aria-label={`Theme: ${themeMode}. Click to switch theme`}
              title={`Theme: ${themeMode}`}
              onClick={onCycleTheme}
            >
              {themeMode === 'dark' ? <IconMoon size={14} /> : <IconSun size={14} />}
              {!collapsed && <span>{themeMode}</span>}
            </button>
            <button
              type="button"
              className="btn btn-sm"
              aria-label="Sign out"
              onClick={() => void signOut()}
            >
              <IconLogout size={14} />
              {!collapsed && <span>Sign Out</span>}
            </button>
          </div>
        </div>
      </nav>

      <div className="main-column">
        <header className="topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="btn btn-ghost btn-icon mobile-menu-btn"
              aria-label="Toggle navigation menu"
              onClick={() => setMobileOpen((v) => !v)}
            >
              <IconMenu size={18} />
            </button>
            <button type="button" className="cmd-trigger" onClick={onOpenPalette}>
              <IconSearch size={14} />
              <span>Jump or run…</span>
              <kbd className="kbd">⌘K</kbd>
            </button>
          </div>

          <div className="topbar-right">
            {identity && (
              <span className="tenant-pill" data-testid="active-tenant-pill">
                {identity.tenant_id}
              </span>
            )}
            {identity?.is_global_admin && (
              <form
                className="inline-row"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (tenantInput.trim()) {
                    switchTenant(tenantInput.trim());
                    setTenantInput('');
                  }
                }}
              >
                <input
                  type="text"
                  className="input mono"
                  aria-label="Switch active tenant"
                  placeholder="tenant-id"
                  value={tenantInput}
                  onChange={(e) => setTenantInput(e.target.value)}
                />
                <button type="submit" className="btn btn-sm">
                  Switch
                </button>
              </form>
            )}
            {lastUpdated && <span className="updated-ts">Updated {lastUpdated}</span>}
            <button type="button" className="btn btn-sm" aria-label="Refresh active view" onClick={onRefresh}>
              <IconRefresh size={14} />
              <span>Refresh</span>
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-icon"
              aria-label="Keyboard shortcuts"
              onClick={() => setShortcutsOpen(true)}
            >
              <IconHelp size={16} />
            </button>
          </div>
        </header>

        {healthState !== 'ok' && (
          <div className={healthState === 'fail' ? 'degraded-bar fail' : 'degraded-bar'} role="status">
            <span>
              System readiness reports <strong>{healthLabel}</strong>. Check Operations for live SLIs.
            </span>
            <button type="button" className="btn btn-sm" onClick={() => onNavigate('operations')}>
              Open Operations
            </button>
          </div>
        )}

        <main className="workspace-content">{children}</main>
      </div>

      {shortcutsOpen && (
        <dialog
          ref={helpDialogRef}
          className="modal-dialog"
          aria-label="Keyboard shortcuts"
          onCancel={(e) => {
            e.preventDefault();
            setShortcutsOpen(false);
          }}
        >
          <div className="modal-header">
            <h2 className="modal-title">Keyboard Shortcuts</h2>
            <button
              type="button"
              className="btn btn-ghost btn-icon"
              aria-label="Close shortcuts dialog"
              onClick={() => setShortcutsOpen(false)}
            >
              <IconClose size={16} />
            </button>
          </div>
          <div className="modal-body">
            <dl className="kv-list">
              <dt><kbd className="kbd">1</kbd>–<kbd className="kbd">7</kbd></dt><dd>Switch workspace</dd>
              <dt><kbd className="kbd">Cmd/Ctrl+K</kbd></dt><dd>Open command palette</dd>
              <dt><kbd className="kbd">/</kbd></dt><dd>Focus table search</dd>
              <dt><kbd className="kbd">j</kbd> / <kbd className="kbd">k</kbd></dt><dd>Navigate table rows</dd>
              <dt><kbd className="kbd">Enter</kbd></dt><dd>Open selected row drawer</dd>
              <dt><kbd className="kbd">r</kbd></dt><dd>Refresh active view</dd>
              <dt><kbd className="kbd">Esc</kbd></dt><dd>Close drawer or modal</dd>
              <dt><kbd className="kbd">?</kbd></dt><dd>Toggle this help modal</dd>
            </dl>
          </div>
        </dialog>
      )}
    </div>
  );
}
