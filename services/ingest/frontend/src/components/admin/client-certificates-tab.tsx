'use client';

import { useState, type FormEvent } from 'react';
import { Check, Copy, FileKey, Plus, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { FileDrop } from '@/components/ui/file-drop';
import { ApiError, apiJson } from '@/lib/api';
import {
  Badge,
  ConfirmDialog,
  ErrorNotice,
  Field,
  LoadingState,
  Modal,
  SectionCard,
  apiSend,
  errorMessage,
  inputClass,
  useAdminList,
} from './admin-shared';
import { useI18n } from '@/i18n/provider';
import type { MessageKey, MessageVars } from '@/i18n/messages';

export type ClientCertificate = {
  id: string;
  name: string;
  description: string | null;
  fingerprint_sha256: string;
  subject: string;
  issuer: string;
  serial_number: string;
  not_before: string;
  not_after: string;
  created_at: string;
  updated_at: string;
  created_by: string | null;
  in_use_by: { id: string; name: string; auth_mode: string }[];
};

export const CLIENT_CERTIFICATES_PATH = '/api/v1/auth/admin/client-certificates';

const EXPIRING_WITHIN_MS = 30 * 24 * 60 * 60 * 1000;

/**
 * Module-level (not inside the component) so its `Date.now()` read is not an
 * impure call during render for react-hooks/purity -- same as statusOf in
 * technical-identities-tab.tsx.
 */
export function certificateExpiry(notAfter: string, t: (key: MessageKey, vars?: MessageVars) => string): { label: string; tone: 'emerald' | 'amber' | 'red' } {
  const remaining = new Date(notAfter).getTime() - Date.now();
  if (remaining <= 0) return { label: t('admin.certificates.status.expired'), tone: 'red' };
  if (remaining <= EXPIRING_WITHIN_MS) return { label: t('admin.certificates.status.expiring'), tone: 'amber' };
  return { label: t('admin.certificates.status.valid'), tone: 'emerald' };
}

export function shortFingerprint(fingerprint: string): string {
  return `${fingerprint.slice(0, 16)}…`;
}

export function ClientCertificatesTab() {
  const { t, formatDate } = useI18n();
  const certificates = useAdminList<ClientCertificate>(CLIENT_CERTIFICATES_PATH);
  const [uploading, setUploading] = useState(false);
  const [deleting, setDeleting] = useState<ClientCertificate | null>(null);
  const [copied, setCopied] = useState<string | null>(null);
  const [notice, setNotice] = useState('');

  async function copy(item: ClientCertificate) {
    try {
      await navigator.clipboard.writeText(item.fingerprint_sha256);
      setCopied(item.id);
    } catch {
      // Clipboard API unavailable -- the fingerprint stays in the title attribute.
    }
  }

  return <div className="space-y-6">
    <SectionCard
      title={t('admin.certificates.title')}
      description={t('admin.certificates.description')}
      actions={<Button variant="outline" size="sm" onClick={() => { setUploading(true); setNotice(''); }}><Plus size={15} />{t('admin.certificates.upload')}</Button>}
    >
      <ErrorNotice message={certificates.error} />
      {notice && <p role="status" className="mb-4 rounded-xl bg-emerald-50 px-4 py-3 text-sm text-emerald-800">{notice}</p>}
      {certificates.loading ? <LoadingState label={t('admin.certificates.loading')} /> : certificates.items.length === 0 ? (
        <div className="flex flex-col items-center gap-3 py-10 text-center">
          <FileKey className="h-9 w-9 text-slate-300" />
          <div><p className="font-medium text-slate-800">{t('admin.certificates.emptyTitle')}</p><p className="mt-1 text-sm text-slate-500">{t('admin.certificates.emptyBody')}</p></div>
        </div>
      ) : <ul className="divide-y divide-slate-100">
        {certificates.items.map(item => {
          const expiry = certificateExpiry(item.not_after, t);
          return <li key={item.id} className="py-4">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <FileKey size={18} className="text-emerald-700" />
                  <h3 className="font-semibold text-slate-950">{item.name}</h3>
                  <Badge tone={expiry.tone}>{expiry.label}</Badge>
                </div>
                {item.description && <p className="mt-1 text-sm text-slate-600">{item.description}</p>}
                <div className="mt-2 flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-slate-500">
                  <span className="break-all">{t('admin.certificates.subject', { subject: item.subject })}</span>
                  <span>{t('admin.certificates.validUntil', { date: formatDate(item.not_after, { dateStyle: 'medium' }) })}</span>
                  <span className="flex items-center gap-1">
                    {t('admin.certificates.fingerprint')}
                    <code className="rounded bg-slate-100 px-1.5 py-0.5" title={item.fingerprint_sha256}>{shortFingerprint(item.fingerprint_sha256)}</code>
                    <button type="button" className="text-slate-400 hover:text-slate-700" onClick={() => copy(item)} aria-label={t('admin.certificates.copyFingerprintAria', { name: item.name })}>
                      {copied === item.id ? <Check size={13} /> : <Copy size={13} />}
                    </button>
                  </span>
                  <span>{t('admin.certificates.usedBy', { list: item.in_use_by.length ? item.in_use_by.map(use => use.name).join(', ') : t('admin.identities.none') })}</span>
                </div>
              </div>
              <Button variant="ghost" size="sm" onClick={() => setDeleting(item)} aria-label={t('admin.certificates.deleteAria', { name: item.name })}><Trash2 size={15} />{t('admin.certificates.delete')}</Button>
            </div>
          </li>;
        })}
      </ul>}
    </SectionCard>

    {uploading && <UploadDialog
      onClose={() => setUploading(false)}
      onUploaded={async () => {
        setUploading(false);
        setNotice(t('admin.certificates.uploadedNotice'));
        await certificates.reload();
      }}
    />}

    {deleting && <ConfirmDialog
      title={t('admin.certificates.deleteTitle')}
      body={<p>{t('admin.certificates.deleteBodyPrefix')} <strong className="text-slate-950">{deleting.name}</strong>{t('admin.certificates.deleteBodySuffix')}</p>}
      confirmLabel={t('admin.certificates.delete')}
      onClose={() => setDeleting(null)}
      onConfirm={async () => {
        try {
          await apiSend(`${CLIENT_CERTIFICATES_PATH}/${encodeURIComponent(deleting.id)}`, { method: 'DELETE' });
        } catch (err) {
          if (err instanceof ApiError && err.status === 409) throw new Error(t('admin.certificates.inUse'));
          throw err;
        }
        setDeleting(null);
        setNotice(t('admin.certificates.deletedNotice'));
        await certificates.reload();
      }}
    />}
  </div>;
}

function UploadDialog({ onClose, onUploaded }: { onClose: () => void; onUploaded: () => Promise<void> }) {
  const { t } = useI18n();
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [pem, setPem] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const canSave = Boolean(name.trim() && pem.trim() && !saving);

  async function readFile(file: File) {
    setPem(await file.text());
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    setSaving(true); setError(null);
    try {
      await apiJson<ClientCertificate>(CLIENT_CERTIFICATES_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, description: description || null, certificate_pem: pem }),
      });
      await onUploaded();
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409 ? t('admin.certificates.duplicate') : errorMessage(err));
      setSaving(false);
    }
  }

  return <Modal title={t('admin.certificates.uploadModalTitle')} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <Field label={t('admin.certificates.nameLabel')} hint={t('admin.certificates.nameHint')}><input className={inputClass} required value={name} onChange={event => setName(event.target.value)} /></Field>
      <Field label={t('admin.certificates.descriptionLabel')}><textarea className={inputClass} rows={2} value={description} onChange={event => setDescription(event.target.value)} /></Field>
      <Field label={t('admin.certificates.pemLabel')} hint={t('admin.certificates.pemHint')}>
        <textarea className={`${inputClass} font-mono text-xs`} rows={8} required value={pem} onChange={event => setPem(event.target.value)} placeholder="-----BEGIN CERTIFICATE-----" />
      </Field>
      <FileDrop className="text-[13px] text-[var(--ink-2)]" accept=".pem,.crt,.cer" label={t('admin.certificates.fileLabel')} onFiles={([picked]) => void readFile(picked.file)} />
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={!canSave}>{saving ? t('admin.certificates.saving') : t('admin.certificates.save')}</Button>
      </div>
    </form>
  </Modal>;
}
