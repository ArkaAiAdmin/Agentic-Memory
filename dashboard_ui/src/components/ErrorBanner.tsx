import { ApiError } from '../api/client';
import { IconFail, IconLock } from './Icons';

export function ErrorBanner({
  error,
  principalId,
  onRetry,
}: {
  error: unknown;
  principalId?: string;
  onRetry?: () => void;
}) {
  if (!error) return null;

  if (error instanceof ApiError && error.status === 403) {
    return (
      <div className="banner banner-fail" role="alert" data-testid="permission-denied-banner">
        <div className="banner-body">
          <IconLock size={16} />
          <div>
            <div className="banner-title">Permission Denied (403)</div>
            <div>{error.message}</div>
            <div className="mono">
              {error.requiredPermission
                ? `Required permission: ${error.requiredPermission}`
                : 'Required permission: elevated role'}
              {principalId ? ` · Principal: ${principalId}` : ''}
              {error.requestId ? ` · Request ID: ${error.requestId}` : ''}
            </div>
          </div>
        </div>
      </div>
    );
  }

  const msg = error instanceof Error ? error.message : String(error);
  const reqId = error instanceof ApiError ? error.requestId : undefined;
  return (
    <div className="banner banner-warn" role="alert">
      <div className="banner-body">
        <IconFail size={16} />
        <div>
          <div className="banner-title">Request Failed</div>
          <div>{msg}</div>
          {reqId && <div className="mono">Request ID: {reqId}</div>}
        </div>
      </div>
      {onRetry && (
        <button type="button" className="btn btn-sm" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}
