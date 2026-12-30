import { IconCheck, IconFail, IconWarn } from './Icons';

export type StatusTone = 'ok' | 'warn' | 'fail' | 'info' | 'neutral';

export function inferStatusTone(raw: string | null | undefined): StatusTone {
  const s = (raw || '').toLowerCase();
  if (['ok', 'pass', 'passed', 'healthy', 'alive', 'valid', 'completed', 'aligned', 'verified', 'verified_checksum', 'confirmed', 'active', 'ready'].includes(s)) {
    return 'ok';
  }
  if (['warn', 'warning', 'degraded', 'pending', 'held', 'running', 'processing', 'unvalidated', 'stale', 'conflict', 'partial', 'unknown', 'never'].includes(s)) {
    return 'warn';
  }
  if (['fail', 'failed', 'error', 'critical', 'broken', 'invalid', 'denied', 'offline', 'divergent', 'overdue', 'retracted', 'revoked', 'unreachable'].includes(s)) {
    return 'fail';
  }
  if (['info', 'enqueued', 'created', 'restored'].includes(s)) {
    return 'info';
  }
  return 'neutral';
}

export function StatusBadge({
  label,
  tone,
}: {
  label: string;
  tone?: StatusTone;
}) {
  const resolved = tone ?? inferStatusTone(label);
  const cls = resolved === 'neutral' ? 'badge' : `badge badge-${resolved}`;
  return (
    <span className={cls}>
      {resolved === 'ok' && <IconCheck size={12} />}
      {resolved === 'warn' && <IconWarn size={12} />}
      {resolved === 'fail' && <IconFail size={12} />}
      <span>{label}</span>
    </span>
  );
}
