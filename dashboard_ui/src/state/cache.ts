import type { AuthIdentity } from '../api/types';

export interface CachedEntry<T> {
  value: T;
  storedAt: number;
}

type ResetListener = () => void;

export class TenantScopedCache {
  private entries = new Map<string, CachedEntry<unknown>>();
  private controllers = new Set<AbortController>();
  private resetListeners = new Set<ResetListener>();
  private epoch = 0;

  getAuthEpoch(): number {
    return this.epoch;
  }

  makeKey(identity: Pick<AuthIdentity, 'principal_id' | 'tenant_id'> | null, resourceKey: string): string | null {
    if (!identity) return null;
    return `${this.epoch}|${identity.principal_id}|${identity.tenant_id}|${resourceKey}`;
  }

  get<T>(identity: Pick<AuthIdentity, 'principal_id' | 'tenant_id'> | null, resourceKey: string): T | undefined {
    const key = this.makeKey(identity, resourceKey);
    if (!key) return undefined;
    const hit = this.entries.get(key);
    return hit ? (hit.value as T) : undefined;
  }

  set<T>(
    identity: Pick<AuthIdentity, 'principal_id' | 'tenant_id'> | null,
    resourceKey: string,
    value: T,
    expectedEpoch?: number,
  ): void {
    if (expectedEpoch !== undefined && expectedEpoch !== this.epoch) {
      return;
    }
    const key = this.makeKey(identity, resourceKey);
    if (!key) return;
    this.entries.set(key, { value, storedAt: Date.now() });
  }

  size(): number {
    return this.entries.size;
  }

  trackController(controller: AbortController): () => void {
    this.controllers.add(controller);
    return () => {
      this.controllers.delete(controller);
    };
  }

  activeRequestCount(): number {
    return this.controllers.size;
  }

  onReset(listener: ResetListener): () => void {
    this.resetListeners.add(listener);
    return () => {
      this.resetListeners.delete(listener);
    };
  }

  invalidateAllAndAbort(): void {
    this.epoch += 1;
    const pending = Array.from(this.controllers);
    this.controllers.clear();
    for (const ctrl of pending) {
      try {
        ctrl.abort();
      } catch {
        // Ignore already-aborted controllers.
      }
    }
    this.entries.clear();
    for (const listener of this.resetListeners) {
      listener();
    }
  }
}

export const queryCache = new TenantScopedCache();
