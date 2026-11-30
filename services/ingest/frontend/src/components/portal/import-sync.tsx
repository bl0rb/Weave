'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { LoaderCircle, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import { apiEndpointLabel, apiRequestLabel, formatRefreshInterval, friendlySyncError, type ImportRun, type ImportSync, type MissingConfluencePage } from '@/lib/imports';
import { INTL_LOCALE } from '@/i18n/config';
import type { MessageKey } from '@/i18n/messages';
import { useI18n } from '@/i18n/provider';

export function ImportSyncButton({ runId, compact = false }: { runId: string; compact?: boolean }) {
  const { t } = useI18n();
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function sync() {
    setBusy(true); setError('');
    try {
      const run = await apiJson<ImportRun>(`/api/v1/import/runs/${encodeURIComponent(runId)}/sync`, { method: 'POST' });
      router.push(`/imports/${run.id}`);
    } catch (error) { setError(error instanceof Error ? error.message : t('portal.importSync.syncFailed')); setBusy(false); }
  }
  return <div className="inline-flex max-w-full flex-col items-start gap-2">
    <Button type="button" size="sm" variant="outline" title={t('portal.importSync.syncNow')} aria-label={t('portal.importSync.syncNow')} disabled={busy} onClick={sync}>
      {busy ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
      {!compact && t('portal.importSync.syncNow')}
    </Button>
    {error && <p role="alert" className="max-w-xs break-words text-sm text-red-700">{error}</p>}
  </div>;
}

export function MissingConfluencePages({ runId, pages, canRemove, onChanged }: {
  runId: string; pages: MissingConfluencePage[]; canRemove: boolean; onChanged: () => Promise<void>;
}) {
  const { t } = useI18n();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');
  async function remove(page: MissingConfluencePage) {
    if (!window.confirm(t('portal.importSync.removeConfirm', { title: page.title || page.page_id }))) return;
    setBusy(page.page_id); setError('');
    try {
      await apiJson(`/api/v1/import/runs/${encodeURIComponent(runId)}/missing/${encodeURIComponent(page.page_id)}/withdraw`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm: true }),
      });
      await onChanged();
    } catch (error) { setError(error instanceof Error ? error.message : t('portal.importSync.removeFailed')); }
    finally { setBusy(null); }
  }
  if (!pages.length) return null;
  return <section className="mb-6 border-y border-amber-200 py-5" aria-labelledby="missing-confluence-title">
    <h2 id="missing-confluence-title" className="text-[17px] font-semibold">{t('portal.importSync.missingHeading')}</h2>
    <p className="mt-2 text-sm text-slate-700">{t('portal.importSync.missingBody')}</p>
    {error && <p role="alert" className="mt-3 text-sm text-red-700">{error}</p>}
    <ul className="mt-4 divide-y divide-slate-200">{pages.map(page => <li key={page.page_id} className="flex flex-wrap items-center justify-between gap-3 py-3">
      <div className="min-w-0 flex-1 break-words"><strong>{page.title || page.page_id}</strong><p className="text-xs text-slate-500">{t('portal.importSync.pageIdLabel', { id: page.page_id })}</p>
        {page.withdrawal_error && <p className="mt-1 text-sm text-amber-800">{t('portal.importSync.withdrawalFailed')}</p>}
      </div>
      {page.withdrawal_status ? <span role="status" className="text-sm">{page.withdrawal_status === 'sent' ? t('portal.importSync.removed') : t('portal.importSync.removalPending')}</span> : canRemove && <Button type="button" size="sm" variant="outline" disabled={busy !== null} onClick={() => remove(page)}>
        {busy === page.page_id ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Trash2 className="h-4 w-4" />}{t('portal.importSync.removeAction')}
      </Button>}
    </li>)}</ul>
  </section>;
}

/** Readable scope of a sync: Confluence page/space, the website crawl scope plus options, or an API's list endpoint. */
export function syncScopeLabel(sync: ImportSync, t: (key: MessageKey, vars?: Record<string, string | number>) => string): string {
  if (sync.source_kind === 'api' || sync.scope_type === 'api') {
    const request = sync.options.api?.list?.request;
    const endpoint = request ? apiRequestLabel(request) : apiEndpointLabel(sync.scope_value);
    return [endpoint, sync.options.include_attachments ? t('portal.importSync.attachments') : null].filter(Boolean).join(' · ');
  }
  if (sync.source_kind === 'website' || sync.scope_type === 'url') {
    const scope = sync.options.crawl_scope === 'page' ? t('portal.importSync.scopePage')
      : sync.options.crawl_scope === 'host' ? t('portal.importSync.scopeHost') : t('portal.importSync.scopePrefix');
    const extras = [sync.options.include_attachments ? t('portal.importSync.linkedDocs') : null, sync.options.legal_source ? t('portal.importSync.legal') : null].filter(Boolean);
    return [scope, ...extras].join(' · ');
  }
  return sync.scope_type === 'space' ? `${t('portal.importSync.scopeConfluenceSpace')} · ${sync.scope_value}` : t('portal.importSync.scopeConfluencePage');
}

/** One import at a glance: origin, scope, schedule, last successful fetch, last run and a readable error. */
export function ImportSyncSummary({ sync }: { sync: ImportSync }) {
  const { t, locale } = useI18n();
  const run = sync.last_run;
  const api = sync.source_kind === 'api' || sync.scope_type === 'api';
  const website = !api && (sync.source_kind === 'website' || sync.scope_type === 'url');
  const when = (value: string) => new Date(value).toLocaleString(INTL_LOCALE[locale], { dateStyle: 'medium', timeStyle: 'short' });
  const schedule = sync.enabled && sync.interval_seconds ? formatRefreshInterval(sync.interval_seconds, locale) : t('portal.importSync.manualOnly');
  const next = sync.enabled && sync.next_refresh_at
    ? new Date(sync.next_refresh_at) <= new Date() ? t('portal.connections.confluence.nextRefreshDue') : t('portal.connections.confluence.nextRefresh', { date: when(sync.next_refresh_at) })
    : null;
  return <div className="min-w-0 text-sm">
    <strong className="block break-words text-[var(--ink)]">{sync.root_page_title || sync.scope_value}</strong>
    <span className="block text-xs text-[var(--muted)]">{t('portal.importSync.origin')}: {api ? t('portal.importSync.originApi') : website ? t('portal.importSync.originWebsite') : t('portal.importSync.originConfluence')} · {sync.source_name}{website && ` · ${sync.scope_value}`}</span>
    <span className="block text-xs text-[var(--muted)]">{t('portal.importSync.scopeLabel')}: {syncScopeLabel(sync, t)}</span>
    <span className="block text-xs text-[var(--muted)]">{t('portal.importSync.schedule')}: {schedule}{next && ` · ${next}`} · {t('portal.importSync.lastSuccess')}: {sync.last_success_at ? when(sync.last_success_at) : t('portal.importSync.never')}</span>
    <span className="block text-xs text-[var(--muted)]">{run
      ? `${t('portal.connections.confluence.lastRun')}: ${when(run.finished_at ?? run.created_at)} · ${t(`portal.connections.confluence.runStatus.${run.status}` as MessageKey)} · ${t('portal.importSync.changedPages', { count: run.pages_imported })}`
      : t('portal.connections.confluence.syncNeverSucceeded')}</span>
    {sync.last_error && <span role="alert" className="block break-words text-xs text-red-700">{t('portal.importSync.errorLabel')}: {friendlySyncError(sync.last_error, locale)}</span>}
  </div>;
}
