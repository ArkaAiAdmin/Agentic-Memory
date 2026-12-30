import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  apiRequest,
  clearCsrfToken,
  isAbortError,
  setActiveTenantOverride,
  setCsrfToken,
  setUnauthorizedHandler,
} from '../api/client';
import type { AuthIdentity } from '../api/types';
import { queryCache } from './cache';

interface AuthContextValue {
  identity: AuthIdentity | null;
  authEpoch: number;
  signOut: () => Promise<void>;
  refreshIdentity: () => Promise<void>;
  switchTenant: (nextTenantId: string) => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used inside AuthGate');
  }
  return ctx;
}

export function AuthGate({ children }: { children: React.ReactNode }) {
  const [identity, setIdentity] = useState<AuthIdentity | null>(null);
  const prevIdentityRef = useRef<AuthIdentity | null>(null);
  const [authEpoch, setAuthEpoch] = useState<number>(queryCache.getAuthEpoch());
  const [booting, setBooting] = useState(true);
  const [bootError, setBootError] = useState<string | null>(null);
  const [tokenInput, setTokenInput] = useState('');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const applyIdentity = useCallback((next: AuthIdentity | null) => {
    const prev = prevIdentityRef.current;
    const changed =
      prev !== null &&
      (next === null || prev.principal_id !== next.principal_id || prev.tenant_id !== next.tenant_id);
    prevIdentityRef.current = next;
    if (changed || (prev === null && next === null)) {
      queryCache.invalidateAllAndAbort();
      setAuthEpoch(queryCache.getAuthEpoch());
    }
    if (next?.csrf_token) {
      setCsrfToken(next.csrf_token);
    } else if (next === null) {
      clearCsrfToken();
      setActiveTenantOverride(null);
    }
    setIdentity(next);
  }, []);

  const refreshIdentity = useCallback(async () => {
    const me = await apiRequest<AuthIdentity>('/api/v1/auth/me', {
      skipUnauthorizedRedirect: true,
    });
    if (me.csrf_token) {
      setCsrfToken(me.csrf_token);
    }
    applyIdentity(me);
  }, [applyIdentity]);

  const forceSignedOut = useCallback(() => {
    clearCsrfToken();
    setActiveTenantOverride(null);
    prevIdentityRef.current = null;
    queryCache.invalidateAllAndAbort();
    setAuthEpoch(queryCache.getAuthEpoch());
    setIdentity(null);
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(forceSignedOut);
    return () => {
      setUnauthorizedHandler(null);
    };
  }, [forceSignedOut]);

  useEffect(() => {
    let active = true;
    setBooting(true);
    setBootError(null);
    apiRequest<AuthIdentity>('/api/v1/auth/me', { skipUnauthorizedRedirect: true })
      .then((me) => {
        if (!active) return;
        if (me.csrf_token) setCsrfToken(me.csrf_token);
        applyIdentity(me);
      })
      .catch((err: unknown) => {
        if (!active || isAbortError(err)) return;
        if (err instanceof ApiError && err.status === 401) {
          applyIdentity(null);
          return;
        }
        setBootError(err instanceof Error ? err.message : 'Unable to verify session');
        applyIdentity(null);
      })
      .finally(() => {
        if (active) setBooting(false);
      });
    return () => {
      active = false;
    };
  }, [applyIdentity]);

  const handleLogin = async (event: React.FormEvent) => {
    event.preventDefault();
    const cleaned = tokenInput.trim();
    if (!cleaned) {
      setLoginError('Enter an operator API token to sign in.');
      return;
    }
    setSubmitting(true);
    setLoginError(null);
    try {
      const loginResp = await apiRequest<Partial<AuthIdentity> & { status?: string }>(
        '/api/v1/auth/login',
        {
          method: 'POST',
          body: { token: cleaned },
          skipUnauthorizedRedirect: true,
        },
      );
      setTokenInput('');
      setActiveTenantOverride(null);
      if (loginResp.csrf_token) {
        setCsrfToken(loginResp.csrf_token);
      }
      if (loginResp.principal_id && loginResp.tenant_id) {
        const nextIdentity: AuthIdentity = {
          principal_id: loginResp.principal_id,
          tenant_id: loginResp.tenant_id,
          roles: Array.isArray(loginResp.roles) ? loginResp.roles : [],
          is_global_admin: Boolean(loginResp.is_global_admin),
          auth_kind: loginResp.auth_kind,
          csrf_token: loginResp.csrf_token,
        };
        applyIdentity(nextIdentity);
      } else {
        await refreshIdentity();
      }
      setBootError(null);
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        setLoginError(err.status === 401 ? 'Invalid or expired API token.' : err.message);
      } else {
        setLoginError('Sign in failed. Check server connectivity.');
      }
    } finally {
      setSubmitting(false);
    }
  };

  const signOut = useCallback(async () => {
    try {
      await apiRequest('/api/v1/auth/logout', {
        method: 'POST',
        skipUnauthorizedRedirect: true,
      });
    } catch {
      // Proceed with local purge regardless of server logout result.
    } finally {
      forceSignedOut();
      setLoginError(null);
    }
  }, [forceSignedOut]);

  const switchTenant = useCallback(
    (nextTenantId: string) => {
      const trimmed = nextTenantId.trim();
      if (!trimmed || !identity || !identity.is_global_admin || trimmed === identity.tenant_id) return;
      const next: AuthIdentity = { ...identity, tenant_id: trimmed };
      setActiveTenantOverride(trimmed);
      prevIdentityRef.current = next;
      queryCache.invalidateAllAndAbort();
      setAuthEpoch(queryCache.getAuthEpoch());
      setIdentity(next);
    },
    [identity],
  );

  if (booting) {
    return (
      <main className="auth-page" aria-busy="true">
        <div className="auth-card">
          <h1 className="auth-title">Agentic Memory</h1>
          <p className="workspace-subtitle">Verifying operator session…</p>
        </div>
      </main>
    );
  }

  if (!identity) {
    return (
      <main className="auth-page">
        <section className="auth-card" aria-labelledby="sign-in-heading">
          <div>
            <h1 id="sign-in-heading" className="auth-title">
              Sign in to Operator Console
            </h1>
            <p className="workspace-subtitle">
              Authenticate with your API or principal token. Sessions use HttpOnly SameSite=Strict cookies with CSRF protection.
            </p>
          </div>
          {bootError && (
            <div className="banner banner-fail" role="alert">
              <span>{bootError}</span>
            </div>
          )}
          {loginError && (
            <div className="banner banner-fail" role="alert">
              <span>{loginError}</span>
            </div>
          )}
          <form onSubmit={handleLogin} className="field" noValidate>
            <label htmlFor="operator-token-input" className="field-label">
              API / Principal Token
            </label>
            <input
              id="operator-token-input"
              name="token"
              type="password"
              className="input mono"
              autoComplete="off"
              autoFocus
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="Paste token…"
              disabled={submitting}
            />
            <button type="submit" className="btn btn-primary" disabled={submitting}>
              {submitting ? 'Signing in…' : 'Sign In'}
            </button>
          </form>
        </section>
      </main>
    );
  }

  return (
    <AuthContext.Provider value={{ identity, authEpoch, signOut, refreshIdentity, switchTenant }}>
      {children}
    </AuthContext.Provider>
  );
}
