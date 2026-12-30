import { queryCache } from '../state/cache';
import type { StructuredApiError } from './types';

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly requiredPermission?: string;
  readonly requestId?: string;
  readonly field?: string;

  constructor(status: number, detail: StructuredApiError) {
    super(detail.message);
    this.name = 'ApiError';
    this.status = status;
    this.code = detail.code;
    this.requestId = detail.request_id;
    this.field = detail.field;
    if (typeof detail.required_permission === 'string') {
      this.requiredPermission = detail.required_permission;
    } else if (detail.required_permission && typeof detail.required_permission === 'object') {
      this.requiredPermission = `${detail.required_permission.resource}:${detail.required_permission.action}`;
    }
  }
}

let inMemoryCsrfToken: string | null = null;
let activeTenantOverride: string | null = null;
let unauthorizedHandler: (() => void) | null = null;

export function setCsrfToken(token: string | null | undefined): void {
  inMemoryCsrfToken = token && token.trim() ? token.trim() : null;
}

export function clearCsrfToken(): void {
  inMemoryCsrfToken = null;
}

export function setActiveTenantOverride(tenantId: string | null | undefined): void {
  activeTenantOverride = tenantId && tenantId.trim() ? tenantId.trim() : null;
}

export function getActiveTenantOverride(): string | null {
  return activeTenantOverride;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export function readCookieValue(name: string): string | null {
  if (typeof document === 'undefined' || !document.cookie) return null;
  const pairs = document.cookie.split(';');
  for (const part of pairs) {
    const idx = part.indexOf('=');
    if (idx === -1) continue;
    const key = part.slice(0, idx).trim();
    if (key === name) {
      try {
        return decodeURIComponent(part.slice(idx + 1).trim());
      } catch {
        return part.slice(idx + 1).trim();
      }
    }
  }
  return null;
}

export function getActiveCsrfToken(): string | null {
  return readCookieValue('am_csrf') || inMemoryCsrfToken;
}

export function parseApiErrorPayload(status: number, body: unknown): ApiError {
  if (body && typeof body === 'object') {
    const record = body as Record<string, unknown>;
    const errField = record.error;
    if (errField && typeof errField === 'object') {
      const structured = errField as Record<string, unknown>;
      const message =
        typeof structured.message === 'string' && structured.message.trim()
          ? structured.message
          : `Request failed (${status})`;
      return new ApiError(status, {
        code: typeof structured.code === 'string' ? structured.code : undefined,
        message,
        required_permission:
          typeof structured.required_permission === 'string' ||
          (structured.required_permission && typeof structured.required_permission === 'object')
            ? (structured.required_permission as StructuredApiError['required_permission'])
            : undefined,
        request_id: typeof structured.request_id === 'string' ? structured.request_id : undefined,
        field: typeof structured.field === 'string' ? structured.field : undefined,
      });
    }
    if (typeof errField === 'string' && errField.trim()) {
      return new ApiError(status, { message: errField });
    }
    if (typeof record.message === 'string' && record.message.trim()) {
      return new ApiError(status, { message: record.message });
    }
  }
  return new ApiError(status, { message: `Request failed with status ${status}` });
}

export function safeExternalUrl(raw: string | null | undefined): string | null {
  if (!raw || typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed, window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
    return null;
  } catch {
    return null;
  }
}

export type QueryParams = Record<string, string | number | boolean | null | undefined>;

export function buildQueryString(params: QueryParams): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    sp.set(k, String(v));
  }
  const encoded = sp.toString();
  return encoded ? `?${encoded}` : '';
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  signal?: AbortSignal;
  skipUnauthorizedRedirect?: boolean;
  headers?: Record<string, string>;
}

function buildHeaders(method: string, hasBody: boolean, extra?: Record<string, string>): Headers {
  const headers = new Headers(extra);
  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json');
  }
  if (hasBody && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  if (activeTenantOverride && !headers.has('X-Tenant-ID')) {
    headers.set('X-Tenant-ID', activeTenantOverride);
  }
  if (MUTATING_METHODS.has(method)) {
    const csrf = getActiveCsrfToken();
    if (csrf) {
      headers.set('X-CSRF-Token', csrf);
    }
  }
  return headers;
}

export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const hasBody = options.body !== undefined;
  const controller = new AbortController();
  const untrack = queryCache.trackController(controller);

  const onExternalAbort = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) {
      controller.abort();
    } else {
      options.signal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }

  try {
    const response = await fetch(path, {
      method,
      credentials: 'same-origin',
      headers: buildHeaders(method, hasBody, options.headers),
      body: hasBody ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });

    const contentType = response.headers.get('content-type') || '';
    const isJson = contentType.includes('application/json');
    const payload = isJson ? await response.json().catch(() => null) : await response.text().catch(() => null);

    if (!response.ok) {
      const apiErr = parseApiErrorPayload(response.status, payload);
      if (response.status === 401 && !options.skipUnauthorizedRedirect) {
        setActiveTenantOverride(null);
        if (unauthorizedHandler) unauthorizedHandler();
      }
      throw apiErr;
    }

    return payload as T;
  } finally {
    untrack();
    if (options.signal) {
      options.signal.removeEventListener('abort', onExternalAbort);
    }
  }
}

export async function apiDownload(
  path: string,
  fallbackFilename: string,
  options: { method?: 'GET' | 'POST'; body?: unknown } = {},
): Promise<{ filename: string; size: number }> {
  const method = options.method ?? 'GET';
  const hasBody = options.body !== undefined;
  const controller = new AbortController();
  const untrack = queryCache.trackController(controller);

  try {
    const response = await fetch(path, {
      method,
      credentials: 'same-origin',
      headers: buildHeaders(method, hasBody, { Accept: '*/*' }),
      body: hasBody ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });

    if (!response.ok) {
      const contentType = response.headers.get('content-type') || '';
      const payload = contentType.includes('application/json')
        ? await response.json().catch(() => null)
        : null;
      const err = parseApiErrorPayload(response.status, payload);
      if (response.status === 401) {
        setActiveTenantOverride(null);
        if (unauthorizedHandler) unauthorizedHandler();
      }
      throw err;
    }

    const disposition = response.headers.get('content-disposition') || '';
    const match = disposition.match(/filename="?([^";\n]+)"?/i);
    const filename = (match && match[1] ? match[1] : fallbackFilename).replace(/[^\w.-]/g, '_');

    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    return { filename, size: blob.size };
  } finally {
    untrack();
  }
}

export function isAbortError(err: unknown): boolean {
  return Boolean(
    err &&
      typeof err === 'object' &&
      ('name' in err ? (err as { name?: string }).name === 'AbortError' : false),
  );
}

export function formatTimestamp(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return '—';
  let date: Date;
  if (typeof value === 'number') {
    date = new Date(value > 1e12 ? value : value * 1000);
  } else {
    const numeric = Number(value);
    if (!Number.isNaN(numeric) && /^\d+(\.\d+)?$/.test(value.trim())) {
      date = new Date(numeric > 1e12 ? numeric : numeric * 1000);
    } else {
      date = new Date(value);
    }
  }
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toISOString().replace('T', ' ').slice(0, 19) + 'Z';
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(bytes)) return '—';
  if (bytes < 1024) return `${bytes} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let val = bytes / 1024;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(1)} ${units[idx]}`;
}
