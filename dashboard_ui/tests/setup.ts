import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach, vi } from 'vitest';
import { clearCsrfToken } from '../src/api/client';
import { queryCache } from '../src/state/cache';

function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(key, String(value));
    },
  };
}

if (typeof window.localStorage === 'undefined' || typeof window.localStorage.clear !== 'function') {
  Object.defineProperty(window, 'localStorage', {
    value: createMemoryStorage(),
    configurable: true,
    writable: true,
  });
}

afterEach(() => {
  cleanup();
  queryCache.invalidateAllAndAbort();
  clearCsrfToken();
  document.cookie = 'am_csrf=; Max-Age=0; path=/';
  window.localStorage.clear();
  window.history.replaceState({}, '', '/ui/');
  vi.restoreAllMocks();
});
