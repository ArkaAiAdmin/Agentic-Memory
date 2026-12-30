import { useEffect, useRef, useState } from 'react';
import { IconClose, IconWarn } from './Icons';

export interface ConfirmModalProps {
  open: boolean;
  targetId: string;
  tenantId: string;
  action: string;
  title: string;
  description: string;
  blastRadius?: string;
  confirmPhrase: string;
  confirmLabel?: string;
  busy?: boolean;
  onConfirm: () => Promise<void> | void;
  onClose: () => void;
}

export function ConfirmModal({
  open,
  targetId,
  tenantId,
  action,
  title,
  description,
  blastRadius,
  confirmPhrase,
  confirmLabel = 'Confirm Action',
  busy = false,
  onConfirm,
  onClose,
}: ConfirmModalProps) {
  const scopeKey = `${open ? '1' : '0'}|${tenantId}|${action}|${targetId}|${confirmPhrase}`;
  const [state, setState] = useState<{ key: string; typed: string; ack: boolean }>({
    key: scopeKey,
    typed: '',
    ack: false,
  });
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  const typed = state.key === scopeKey ? state.typed : '';
  const ack = state.key === scopeKey ? state.ack : false;

  useEffect(() => {
    setState({ key: scopeKey, typed: '', ack: false });
  }, [scopeKey]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') {
          dialog.showModal();
        } else {
          dialog.setAttribute('open', '');
        }
      }
    } else if (dialog.open) {
      if (typeof dialog.close === 'function') {
        dialog.close();
      } else {
        dialog.removeAttribute('open');
      }
    }
  }, [open]);

  if (!open) {
    return null;
  }

  const ready = typed === confirmPhrase && ack && !busy;

  return (
    <dialog
      ref={dialogRef}
      className="modal-dialog"
      aria-labelledby="confirm-modal-title"
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) onClose();
      }}
    >
      <div className="modal-header">
        <div className="inline-row">
          <IconWarn size={18} />
          <h2 id="confirm-modal-title" className="modal-title">
            {title}
          </h2>
        </div>
        <button
          type="button"
          className="btn btn-ghost btn-icon"
          aria-label="Close confirmation dialog"
          onClick={onClose}
          disabled={busy}
        >
          <IconClose size={16} />
        </button>
      </div>
      <div className="modal-body">
        <p>{description}</p>
        <dl className="kv-list">
          <dt>Target</dt>
          <dd className="mono">{targetId}</dd>
          <dt>Tenant</dt>
          <dd className="mono">{tenantId}</dd>
          <dt>Action</dt>
          <dd className="mono">{action}</dd>
          {blastRadius && (
            <>
              <dt>Impact</dt>
              <dd>{blastRadius}</dd>
            </>
          )}
        </dl>
        <label className="field">
          <span className="field-label">
            Type <strong className="mono">{confirmPhrase}</strong> to confirm
          </span>
          <input
            type="text"
            className="input mono"
            value={typed}
            autoComplete="off"
            spellCheck={false}
            placeholder={confirmPhrase}
            onChange={(e) => setState({ key: scopeKey, typed: e.target.value, ack })}
            disabled={busy}
          />
        </label>
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={ack}
            onChange={(e) => setState({ key: scopeKey, typed, ack: e.target.checked })}
            disabled={busy}
          />
          <span>I understand this action targets {targetId} in tenant {tenantId}.</span>
        </label>
      </div>
      <div className="modal-footer">
        <button type="button" className="btn" onClick={onClose} disabled={busy}>
          Cancel
        </button>
        <button
          type="button"
          className="btn btn-danger"
          disabled={!ready}
          onClick={() => {
            if (ready) void onConfirm();
          }}
        >
          {busy ? 'Executing…' : confirmLabel}
        </button>
      </div>
    </dialog>
  );
}
