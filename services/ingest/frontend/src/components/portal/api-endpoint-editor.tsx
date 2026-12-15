'use client';

import { useState } from 'react';
import { Eye, LoaderCircle } from 'lucide-react';
import { apiJson } from '@/lib/api';
import { Button } from '@/components/ui/button';
import { jsonBody, portalError } from '@/lib/portal';
import { attachmentsProblem, splitPaths, validateEndpointConfig } from '@/lib/api-sources';
import type { ApiEndpointConfig, ApiHttpMethod, ApiPreviewResponse } from '@/lib/imports';
import { useI18n } from '@/i18n/provider';
import { Notice, RequiredMark } from './shared';
import { backendText } from '@/i18n/backend';

const PREVIEW_MARKDOWN_CHARS = 2000;

/**
 * Editor for an API source's endpoint config (options.api): the core fields
 * as inputs plus the full object as JSON, validated on blur. Parse errors stay
 * inline and keep the last valid config; a valid edit replaces the config, so
 * the fields always reflect it. Fields that only the JSON covers (pagination
 * details, metadata, attachment calls, skip_statuses …) are kept untouched.
 */
export function ApiEndpointEditor({ value, onChange, onValidityChange }: {
  value: ApiEndpointConfig; onChange: (next: ApiEndpointConfig) => void; onValidityChange: (valid: boolean) => void;
}) {
  const { t } = useI18n();
  // null: show the current value; otherwise the text being typed.
  const [jsonDraft, setJsonDraft] = useState<string | null>(null);
  const [jsonError, setJsonError] = useState('');
  const [contentDraft, setContentDraft] = useState<string | null>(null);
  const pagination = value.list.pagination ?? { type: 'none' as const };
  const paged = pagination.type !== 'none';
  const attachmentsEnabled = Boolean(value.attachments?.enabled);
  const attachmentsError = attachmentsProblem(value);

  const update = (next: ApiEndpointConfig) => { onChange(next); setJsonDraft(null); setJsonError(''); onValidityChange(true); };
  const updateList = (patch: Partial<ApiEndpointConfig['list']>) => update({ ...value, list: { ...value.list, ...patch } });
  const updateListRequest = (patch: { method?: ApiHttpMethod; path?: string }) => updateList({ request: { ...value.list.request, ...patch } });

  function applyJson() {
    if (jsonDraft === null) return;
    let parsed: unknown;
    try { parsed = JSON.parse(jsonDraft); }
    catch (err) {
      setJsonError(t('portal.sourceForm.apiJsonInvalid', { detail: err instanceof Error ? err.message : String(err) }));
      onValidityChange(false);
      return;
    }
    const problem = validateEndpointConfig(parsed);
    if (problem) { setJsonError(t(problem)); onValidityChange(false); return; }
    update(parsed as ApiEndpointConfig);
  }

  return <div className="grid gap-4">
    <div className="grid gap-4 sm:grid-cols-[130px_1fr]">
      <label>{t('portal.sourceForm.apiListMethodLabel')}<select value={value.list.request.method} onChange={event => updateListRequest({ method: event.target.value as ApiHttpMethod })}><option value="GET">GET</option><option value="POST">POST</option></select></label>
      <label>{t('portal.sourceForm.apiListPathLabel')}<RequiredMark /><input required value={value.list.request.path} onChange={event => updateListRequest({ path: event.target.value })} placeholder="/items" spellCheck={false} /></label>
    </div>
    <div className="grid gap-4 sm:grid-cols-3">
      <label>{t('portal.sourceForm.apiItemsPathLabel')}<input value={value.list.items_path ?? ''} onChange={event => updateList({ items_path: event.target.value })} placeholder="$" spellCheck={false} /></label>
      <label>{t('portal.sourceForm.apiIdPathLabel')}<RequiredMark /><input required value={value.list.id_path ?? ''} onChange={event => updateList({ id_path: event.target.value })} placeholder="id" spellCheck={false} /></label>
      {paged && <label>{t('portal.sourceForm.apiPageSizeLabel')}<input type="number" min={1} max={1000} value={pagination.page_size ?? 50}
        onChange={event => { const size = Number(event.target.value); if (event.target.value && Number.isFinite(size)) updateList({ pagination: { ...pagination, page_size: Math.min(1000, Math.max(1, Math.round(size))) } }); }} /></label>}
    </div>
    {paged && <p className="portal-field-hint -mt-2">{t('portal.sourceForm.apiPageSizeHint')}</p>}
    <label>{t('portal.sourceForm.apiDetailPathLabel')}<RequiredMark /><input required value={value.detail.request.path} onChange={event => update({ ...value, detail: { ...value.detail, request: { ...value.detail.request, path: event.target.value } } })} placeholder="/items/{id}" spellCheck={false} /></label>
    <p className="portal-field-hint -mt-2">{t('portal.sourceForm.apiDetailPathHint')}</p>
    <div className="grid gap-4 sm:grid-cols-[1fr_180px]">
      <label>{t('portal.sourceForm.apiTitlePathLabel')}<input value={value.title_path ?? ''} onChange={event => update({ ...value, title_path: event.target.value || null })} placeholder="title" spellCheck={false} /></label>
      <label>{t('portal.sourceForm.apiContentFormatLabel')}<select value={value.content_format ?? 'html'} onChange={event => update({ ...value, content_format: event.target.value as ApiEndpointConfig['content_format'] })}>
        <option value="html">HTML</option><option value="markdown">Markdown</option><option value="text">{t('portal.sourceForm.apiContentFormatText')}</option>
      </select></label>
    </div>
    <label>{t('portal.sourceForm.apiContentPathsLabel')}<RequiredMark /><textarea required rows={2} spellCheck={false} value={contentDraft ?? value.content_paths.join('\n')}
      onChange={event => { setContentDraft(event.target.value); const paths = splitPaths(event.target.value); if (paths.length) update({ ...value, content_paths: paths.slice(0, 10) }); }}
      onBlur={() => setContentDraft(null)} /></label>
    <p className="portal-field-hint -mt-2">{t('portal.sourceForm.apiContentPathsHint')}</p>
    <label>{t('portal.sourceForm.apiLinkTemplateLabel')}<input value={value.link_template ?? ''} onChange={event => update({ ...value, link_template: event.target.value.trim() ? event.target.value : null })} placeholder="https://wissen.example.com/text/{id}" spellCheck={false} /></label>
    <p className="portal-field-hint -mt-2">{t('portal.sourceForm.apiLinkTemplateHint')}</p>
    <label className="portal-choice"><input type="checkbox" checked={attachmentsEnabled} onChange={event => update({ ...value, attachments: { ...(value.attachments ?? {}), enabled: event.target.checked } })} />{t('portal.sourceForm.apiAttachmentsLabel')}</label>
    {attachmentsError && <p className="portal-field-hint -mt-2 text-red-700" role="alert">{t(attachmentsError)}</p>}
    <details className="portal-quality-legend">
      <summary>{t('portal.sourceForm.apiJsonSummary')}</summary>
      <label className="mt-3 block">{t('portal.sourceForm.apiJsonLabel')}<textarea rows={16} spellCheck={false} className="font-mono text-xs" aria-invalid={jsonError ? true : undefined}
        value={jsonDraft ?? JSON.stringify(value, null, 2)} onChange={event => setJsonDraft(event.target.value)} onBlur={applyJson} /></label>
      {jsonError ? <p className="portal-field-hint text-red-700" role="alert">{jsonError}</p> : <p className="portal-field-hint">{t('portal.sourceForm.apiJsonHint')}</p>}
    </details>
    <p className="portal-field-hint -mt-2 text-amber-800">{t('portal.sourceForm.apiNoSecretsHint')}</p>
  </div>;
}

/** "Vorschau": first list page plus up to three converted records, without writing anything. */
export function ApiPreview({ sourceId, config, disabled }: { sourceId: string; config: ApiEndpointConfig; disabled: boolean }) {
  const { t, locale } = useI18n();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<ApiPreviewResponse | null>(null);
  const first = result?.samples.find(sample => !sample.error) ?? result?.samples[0];

  async function preview() {
    setLoading(true); setError(''); setResult(null);
    try { setResult(await apiJson<ApiPreviewResponse>(`/api/v1/import/sources/${encodeURIComponent(sourceId)}/api-preview`, jsonBody({ api: config }))); }
    catch (err) { setError(portalError(err, locale)); }
    finally { setLoading(false); }
  }

  return <div className="grid gap-3">
    <div className="flex flex-wrap items-center gap-3">
      <Button type="button" variant="outline" size="sm" disabled={disabled || loading} onClick={() => void preview()}>
        {loading ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Eye className="h-4 w-4" />}{t('portal.sourceForm.apiPreviewButton')}
      </Button>
      <span className="portal-field-hint !mt-0">{t('portal.sourceForm.apiPreviewHint')}</span>
    </div>
    {error && <Notice error>{error}</Notice>}
    {result && <section aria-label={t('portal.sourceForm.apiPreviewResultAria')} className="grid gap-3 rounded-lg border border-[var(--line)] p-4 text-sm">
      {!result.ok && <Notice error>{t('portal.sourceForm.apiPreviewFailed', { detail: backendText(result.detail || '') })}</Notice>}
      {result.ok && <p>{result.total != null ? t('portal.sourceForm.apiPreviewTotal', { count: result.total }) : t('portal.sourceForm.apiPreviewFirstPage', { count: result.items_on_first_page ?? result.samples.length })}</p>}
      {result.ok && result.detail && <p className="portal-field-hint !mt-0">{backendText(result.detail)}</p>}
      {result.samples.length > 0 && <ul className="grid gap-1">{result.samples.map(sample => <li key={sample.id}>
        <strong>{sample.title || sample.id}</strong>
        <span className="text-[var(--muted)]"> · {t('portal.sourceForm.apiPreviewId', { id: sample.id })}{sample.version && ` · ${t('portal.sourceForm.apiPreviewVersion', { version: sample.version })}`}</span>
        {sample.source_url && <> · <a className="font-medium text-[var(--accent)] underline" href={sample.source_url} target="_blank" rel="noopener noreferrer">{t('portal.sourceForm.apiPreviewOpen')}</a></>}
        {sample.error && <span className="block text-red-700">{backendText(sample.error)}</span>}
      </li>)}</ul>}
      {first && !first.error && <>
        <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded-md bg-[var(--surface-2)] p-3 text-xs">{first.markdown.length > PREVIEW_MARKDOWN_CHARS ? `${first.markdown.slice(0, PREVIEW_MARKDOWN_CHARS)}…` : first.markdown}</pre>
        {Object.keys(first.metadata).length > 0 && <dl className="grid gap-x-4 gap-y-1 text-xs sm:grid-cols-[minmax(0,180px)_1fr]">
          {Object.entries(first.metadata).map(([key, entry]) => <div key={key} className="contents"><dt className="font-semibold">{key}</dt><dd className="break-words">{typeof entry === 'string' ? entry : JSON.stringify(entry)}</dd></div>)}
        </dl>}
        <p className="text-xs">{t('portal.sourceForm.apiPreviewTags')}: {first.tags.length ? first.tags.join(', ') : '—'}</p>
        <div className="text-xs">{t('portal.sourceForm.apiPreviewAttachments', { count: first.attachments.length })}
          {first.attachments.length > 0 && <ul className="mt-1 list-disc pl-5">{first.attachments.map(attachment => <li key={attachment.id}>{attachment.filename || attachment.id}{attachment.media_type && ` (${attachment.media_type})`}</li>)}</ul>}
        </div>
      </>}
    </section>}
  </div>;
}
