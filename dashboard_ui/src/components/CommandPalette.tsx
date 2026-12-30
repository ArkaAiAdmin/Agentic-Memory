import { useEffect, useMemo, useRef, useState } from 'react';
import type { WorkspaceId } from '../api/types';
import { IconClose } from './Icons';

export interface PaletteCommand {
  id: string;
  label: string;
  shortcut?: string;
  group: string;
  run: () => void;
}

export function CommandPalette({
  open,
  onClose,
  onNavigate,
  onRefresh,
  onToggleTheme,
}: {
  open: boolean;
  onClose: () => void;
  onNavigate: (workspace: WorkspaceId) => void;
  onRefresh: () => void;
  onToggleTheme: () => void;
}) {
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const dialogRef = useRef<HTMLDialogElement | null>(null);

  const commands = useMemo<PaletteCommand[]>(
    () => [
      { id: 'ws-overview', label: 'Go to Overview', shortcut: '1', group: 'Workspaces', run: () => onNavigate('overview') },
      { id: 'ws-memories', label: 'Go to Memories', shortcut: '2', group: 'Workspaces', run: () => onNavigate('memories') },
      { id: 'ws-knowledge', label: 'Go to Knowledge Graph', shortcut: '3', group: 'Workspaces', run: () => onNavigate('knowledge') },
      { id: 'ws-compliance', label: 'Go to Compliance & GDPR', shortcut: '4', group: 'Workspaces', run: () => onNavigate('compliance') },
      { id: 'ws-audit', label: 'Go to Audit & SIEM', shortcut: '5', group: 'Workspaces', run: () => onNavigate('audit') },
      { id: 'ws-operations', label: 'Go to Operations', shortcut: '6', group: 'Workspaces', run: () => onNavigate('operations') },
      { id: 'ws-system', label: 'Go to System', shortcut: '7', group: 'Workspaces', run: () => onNavigate('system') },
      { id: 'act-refresh', label: 'Refresh active view', shortcut: 'r', group: 'Actions', run: onRefresh },
      { id: 'act-theme', label: 'Toggle color theme', group: 'Actions', run: onToggleTheme },
    ],
    [onNavigate, onRefresh, onToggleTheme],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return commands;
    return commands.filter((c) => c.label.toLowerCase().includes(q) || c.group.toLowerCase().includes(q));
  }, [commands, query]);

  useEffect(() => {
    setQuery('');
    setActiveIndex(0);
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') dialog.showModal();
        else dialog.setAttribute('open', '');
      }
    } else if (dialog.open) {
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    }
  }, [open]);

  if (!open) return null;

  return (
    <dialog
      ref={dialogRef}
      className="modal-dialog"
      aria-label="Command palette"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="modal-header">
        <input
          type="search"
          className="input"
          autoFocus
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setActiveIndex(0);
          }}
          onKeyDown={(e) => {
            if (e.key === 'ArrowDown') {
              e.preventDefault();
              setActiveIndex((i) => Math.min(filtered.length - 1, i + 1));
            } else if (e.key === 'ArrowUp') {
              e.preventDefault();
              setActiveIndex((i) => Math.max(0, i - 1));
            } else if (e.key === 'Enter' && filtered[activeIndex]) {
              e.preventDefault();
              filtered[activeIndex].run();
              onClose();
            }
          }}
          placeholder="Jump to workspace or run action…"
          aria-label="Search commands"
        />
        <button type="button" className="btn btn-ghost btn-icon" aria-label="Close command palette" onClick={onClose}>
          <IconClose size={16} />
        </button>
      </div>
      <div className="modal-body">
        <div className="palette-list" role="listbox">
          {filtered.length === 0 && <div className="workspace-subtitle">No matching commands.</div>}
          {filtered.map((cmd, idx) => (
            <button
              key={cmd.id}
              type="button"
              role="option"
              aria-selected={idx === activeIndex}
              className="palette-item"
              onClick={() => {
                cmd.run();
                onClose();
              }}
            >
              <span>{cmd.label}</span>
              {cmd.shortcut && <kbd className="kbd">{cmd.shortcut}</kbd>}
            </button>
          ))}
        </div>
      </div>
    </dialog>
  );
}
