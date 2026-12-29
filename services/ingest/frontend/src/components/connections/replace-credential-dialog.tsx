'use client';

import { useState } from 'react';
import { LoaderCircle } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import { ErrorNotice, errorMessage, Field, inputClass, Modal } from '@/components/admin/admin-shared';
import type { ImportAuthType, ImportSource } from '@/lib/imports';
import type { MessageKey } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';

const CREDENTIAL_LABEL: Partial<Record<ImportAuthType, MessageKey>> = {
  cloud_basic: 'portal.connections.confluence.apiTokenLabel',
  pat_bearer: 'portal.connections.confluence.patLabel',
  http_basic: 'portal.connections.website.passwordLabel',
};

export function ReplaceCredentialDialog({ source, cooldownSeconds, onClose, onSaved }: {
  source: ImportSource; cooldownSeconds: number; onClose: () => void; onSaved: (updated: ImportSource) => void;
}) {
  const { t } = useI18n();
  const withUsername = source.auth_type === 'cloud_basic' || source.auth_type === 'http_basic';
  const [username, setUsername] = useState(source.auth_username ?? '');
  const [credential, setCredential] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onSaved(await apiJson<ImportSource>(`/api/v1/import/sources/${encodeURIComponent(source.id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ credential: credential.trim(), ...(withUsername ? { auth_username: username.trim() } : {}) }),
      }));
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  }

  return (
    <Modal title={t('portal.connections.confluence.replaceCredentialTitle', { name: source.name })} onClose={busy ? () => {} : onClose}>
      <form onSubmit={submit} className="space-y-4">
        <p className="text-sm text-slate-600">{t('portal.connections.confluence.replaceCredentialHint')}</p>
        {withUsername && (
          <Field label={t(source.auth_type === 'cloud_basic' ? 'portal.connections.confluence.emailLabel' : 'portal.connections.website.usernameLabel')}>
            <input value={username} onChange={(e) => setUsername(e.target.value)} type={source.auth_type === 'cloud_basic' ? 'email' : 'text'} className={inputClass} required autoComplete="off" />
          </Field>
        )}
        <Field label={t(CREDENTIAL_LABEL[source.auth_type] ?? 'portal.connections.website.tokenLabel')} hint={t('portal.connections.confluence.credentialHint')}>
          <input value={credential} onChange={(e) => setCredential(e.target.value)} type="password" className={inputClass} required autoFocus autoComplete="new-password" data-1p-ignore data-lpignore="true" />
        </Field>
        <ErrorNotice message={error} />
        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={busy}>{t('portal.connections.confluence.cancel')}</Button>
          <Button type="submit" size="sm" disabled={busy || cooldownSeconds > 0 || !credential.trim()}>
            {busy && <LoaderCircle className="h-4 w-4 animate-spin" />}
            {cooldownSeconds > 0 ? t('portal.connections.confluence.replaceCredentialCooldown', { seconds: cooldownSeconds }) : t('portal.connections.confluence.replaceCredentialSave')}
          </Button>
        </div>
      </form>
    </Modal>
  );
}
