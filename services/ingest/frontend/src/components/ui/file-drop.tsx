'use client';

import { useId, useState, type DragEvent, type ReactNode } from 'react';
import { FileText, FileUp, FolderUp, X } from 'lucide-react';
import { buttonVariants } from '@/components/ui/button';
import { useI18n } from '@/i18n/provider';
import { filterPicked, pickedFromDrop, pickedFromList, type PickedFile } from '@/lib/upload-files';

const formatSize = (bytes: number) => bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;

/**
 * Drop zone with picker buttons, used for every upload. The native inputs sit inside the
 * buttons (visually hidden, still focusable) and are named by `label`. Dropped and chosen
 * files are checked against `accept`, which the browser does not do for drops or folders.
 * Single-file fields pass the chosen `file` back in to show it with a remove button; `required`
 * applies to them only (the input is emptied after each pick, so a list keeps its own check).
 */
export function FileDrop({ label, hint, accept, multiple = false, folders = false, required, disabled, file, onClear, onFiles, onError, className }: {
  label: ReactNode;
  hint?: ReactNode;
  accept?: string;
  multiple?: boolean;
  /** Adds a folder button; folders, chosen or dropped, are read with all subfolders. */
  folders?: boolean;
  required?: boolean;
  disabled?: boolean;
  file?: File | null;
  onClear?: () => void;
  onFiles: (files: PickedFile[]) => void;
  onError?: (error: unknown) => void;
  className?: string;
}) {
  const { t } = useI18n();
  const id = useId();
  const [dragging, setDragging] = useState(false);
  const [rejected, setRejected] = useState(0);
  const compact = !multiple && !folders;

  function take(picked: PickedFile[]) {
    const { accepted, rejected: skipped } = filterPicked(picked, accept);
    setRejected(skipped);
    const chosen = multiple ? accepted : accepted.slice(0, 1);
    if (chosen.length) onFiles(chosen);
  }

  function drop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragging(false);
    if (disabled) return;
    if (folders) void pickedFromDrop(event.dataTransfer).then(take, onError);
    else take(pickedFromList(event.dataTransfer.files));
  }

  const picker = (folder: boolean) => <label className={buttonVariants({ variant: 'outline', size: compact ? 'sm' : 'default' })} data-disabled={disabled || undefined}>
    {folder ? <FolderUp size={16} aria-hidden="true" /> : <FileUp size={16} aria-hidden="true" />}
    <span id={`${id}-${folder ? 'folder' : 'files'}`}>{folder ? t('common.fileDrop.chooseFolder') : multiple ? t('common.fileDrop.chooseFiles') : t('common.fileDrop.chooseFile')}</span>
    <input type="file" disabled={disabled} required={required && !multiple && !file} multiple={multiple || folder} accept={folder ? undefined : accept}
      aria-labelledby={`${id}-label ${id}-${folder ? 'folder' : 'files'}`}
      ref={folder ? input => { if (input) input.webkitdirectory = true; } : undefined}
      onChange={event => { take(pickedFromList(event.target.files)); event.target.value = ''; }} />
  </label>;

  return <div className={['file-drop-field', className].filter(Boolean).join(' ')}>
    <span id={`${id}-label`} className="file-drop-label">{label}</span>
    <div className="file-drop" data-compact={compact || undefined} data-dragging={dragging || undefined} data-disabled={disabled || undefined}
      onDragOver={event => { if (disabled || !event.dataTransfer.types.includes('Files')) return; event.preventDefault(); event.dataTransfer.dropEffect = 'copy'; setDragging(true); }}
      onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false); }}
      onDrop={drop}>
      <FileUp size={compact ? 22 : 28} aria-hidden="true" />
      <div className="file-drop-text">
        <strong>{folders ? t('common.fileDrop.dropFilesAndFolders') : multiple ? t('common.fileDrop.dropFiles') : t('common.fileDrop.dropFile')}</strong>
        {hint && <span>{hint}</span>}
      </div>
      <div className="file-drop-buttons">{picker(false)}{folders && picker(true)}</div>
    </div>
    {file && <div className="file-drop-chosen">
      <FileText size={16} aria-hidden="true" /><span title={file.name}>{file.name}</span><small>{formatSize(file.size)}</small>
      {onClear && <button type="button" disabled={disabled} aria-label={t('common.fileDrop.remove', { name: file.name })} onClick={() => { setRejected(0); onClear(); }}><X size={15} aria-hidden="true" /></button>}
    </div>}
    {rejected > 0 && <p className="file-drop-rejected" role="status">{t('common.fileDrop.rejected', { count: rejected })}</p>}
  </div>;
}
