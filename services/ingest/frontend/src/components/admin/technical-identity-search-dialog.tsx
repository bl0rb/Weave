'use client';

import { useState, type FormEvent, type ReactNode } from 'react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import type { Classification } from '@/lib/document-freshness';
import { ErrorNotice, Field, Modal, errorMessage, inputClass } from './admin-shared';
import { useI18n } from '@/i18n/provider';

/** Values Weave-API's /v1/search uses for fields a request does not send; only the set ones are stored. */
export type SearchDefaults = {
  top_k?: number;
  final_k?: number;
  rerank?: boolean;
  min_score?: number;
  mode?: 'hybrid' | 'semantic' | 'lexical';
  semantic_weight?: number;
  dedupe?: 'document' | 'none';
  max_chars_per_hit?: number;
  snippet?: boolean;
  timeout_ms?: number;
  filters?: {
    tags?: string[];
    document_type?: string;
    language?: string;
    source?: string;
    max_classification?: Classification;
  };
};

export type SearchSettings = {
  // Optional: an Ingest before migration 0083 does not send them.
  search_defaults?: SearchDefaults;
  rate_limit_per_minute?: number | null;
  log_search_questions?: boolean;
};

/** Form state: '' = not set. */
type Draft = Record<Exclude<keyof SearchDefaults, 'filters'> | keyof NonNullable<SearchDefaults['filters']> | 'rate_limit', string>;

const text = (value: string | number | boolean | null | undefined) => (value === null || value === undefined ? '' : String(value));
const number = (value: string) => (value.trim() === '' ? undefined : Number(value));
const boolean = (value: string) => (value === '' ? undefined : value === 'true');

/** Undefined fields are left out by JSON.stringify, so only what is set is sent. */
function searchDefaults(draft: Draft): SearchDefaults {
  const tags = draft.tags.split('\n').map(tag => tag.trim()).filter(Boolean);
  const filters: SearchDefaults['filters'] = {
    tags: tags.length > 0 ? tags : undefined,
    document_type: draft.document_type.trim() || undefined,
    language: draft.language.trim() || undefined,
    source: draft.source.trim() || undefined,
    max_classification: (draft.max_classification || undefined) as Classification | undefined,
  };
  return {
    top_k: number(draft.top_k),
    final_k: number(draft.final_k),
    rerank: boolean(draft.rerank),
    min_score: number(draft.min_score),
    mode: (draft.mode || undefined) as SearchDefaults['mode'],
    semantic_weight: number(draft.semantic_weight),
    dedupe: (draft.dedupe || undefined) as SearchDefaults['dedupe'],
    max_chars_per_hit: number(draft.max_chars_per_hit),
    snippet: boolean(draft.snippet),
    timeout_ms: number(draft.timeout_ms),
    filters: Object.values(filters).some(Boolean) ? filters : undefined,
  };
}

/**
 * Search defaults, rate limit and stored questions of one technical identity.
 * Weave-API alone applies them (contracts/technical-identities.md), which the
 * dialog says first: Weave-Tools (MCP and REST) ignores them.
 */
export function SearchDialog({ identity, path, onClose, onSaved }: {
  identity: SearchSettings & { name: string; auth_mode?: string };
  path: string;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const { t } = useI18n();
  const saved = identity.search_defaults ?? {};
  const [draft, setDraft] = useState<Draft>({
    top_k: text(saved.top_k),
    final_k: text(saved.final_k),
    rerank: text(saved.rerank),
    min_score: text(saved.min_score),
    mode: text(saved.mode),
    semantic_weight: text(saved.semantic_weight),
    dedupe: text(saved.dedupe),
    max_chars_per_hit: text(saved.max_chars_per_hit),
    snippet: text(saved.snippet),
    timeout_ms: text(saved.timeout_ms),
    tags: (saved.filters?.tags ?? []).join('\n'),
    document_type: text(saved.filters?.document_type),
    language: text(saved.filters?.language),
    source: text(saved.filters?.source),
    max_classification: text(saved.filters?.max_classification),
    rate_limit: text(identity.rate_limit_per_minute),
  });
  const [logQuestions, setLogQuestions] = useState(identity.log_search_questions ?? false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = (key: keyof Draft, value: string) => setDraft(current => ({
    ...current,
    [key]: value,
    // Combinations the backend rejects: the value that lost its meaning goes.
    ...(key === 'rerank' && value === 'false' && { min_score: '' }),
    ...(key === 'mode' && (value === 'semantic' || value === 'lexical') && { semantic_weight: '' }),
  }));

  async function save(event: FormEvent) {
    event.preventDefault();
    if (saving) return;
    setSaving(true); setError(null);
    try {
      await apiJson(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          search_defaults: searchDefaults(draft),
          // Sent as null: clears the limit.
          rate_limit_per_minute: number(draft.rate_limit) ?? null,
          log_search_questions: logQuestions,
        }),
      });
      await onSaved();
    } catch (err) { setError(errorMessage(err)); setSaving(false); }
  }

  const numberField = (key: keyof Draft, label: string, hint: string, min: number, max: number, options: { step?: 'any'; disabled?: boolean } = {}) =>
    <Field label={label} hint={hint}>
      <input className={inputClass} type="number" min={min} max={max} step={options.step} disabled={options.disabled} value={draft[key]} placeholder={t('admin.identities.search.default')} onChange={event => set(key, event.target.value)} />
    </Field>;
  const selectField = (key: keyof Draft, label: string, hint: string, unset: string, options: ReactNode) =>
    <Field label={label} hint={hint}>
      <select className={inputClass} value={draft[key]} onChange={event => set(key, event.target.value)}>
        <option value="">{unset}</option>
        {options}
      </select>
    </Field>;
  const textField = (key: keyof Draft, label: string, hint: string, maxLength: number) =>
    <Field label={label} hint={hint}>
      <input className={inputClass} maxLength={maxLength} value={draft[key]} onChange={event => set(key, event.target.value)} />
    </Field>;
  const standard = t('admin.identities.search.default');
  const onOff = <><option value="true">{t('admin.identities.search.on')}</option><option value="false">{t('admin.identities.search.off')}</option></>;

  return <Modal title={t('admin.identities.search.modalTitle', { name: identity.name })} onClose={onClose}>
    <ErrorNotice message={error} />
    <form className="space-y-5" onSubmit={save}>
      <p className="text-sm text-slate-600">{t('admin.identities.search.apiOnly')}</p>
      {(identity.auth_mode ?? 'bearer') !== 'bearer' && <p role="status" className="text-sm text-amber-700">{t('admin.identities.search.bearerOnly')}</p>}

      {numberField('rate_limit', t('admin.identities.search.rateLimitLabel'), t('admin.identities.search.rateLimitHint'), 1, 6000)}

      {selectField('max_classification', t('admin.identities.search.maxClassificationLabel'), t('admin.identities.search.maxClassificationHint'), t('admin.identities.search.maxClassification.none'), <>
        <option value="public">{t('admin.identities.search.maxClassification.public')}</option>
        <option value="internal">{t('admin.identities.search.maxClassification.internal')}</option>
        <option value="confidential">{t('admin.identities.search.maxClassification.confidential')}</option>
      </>)}

      <fieldset>
        <legend className="text-sm font-medium text-slate-700">{t('admin.identities.search.defaultsLegend')}</legend>
        <p className="mt-1 text-xs text-slate-400">{t('admin.identities.search.defaultsHint')}</p>
        <div className="mt-3 grid gap-4 sm:grid-cols-2">
          {numberField('top_k', t('admin.identities.search.topKLabel'), t('admin.identities.search.topKHint'), 1, 50)}
          {numberField('final_k', t('admin.identities.search.finalKLabel'), t('admin.identities.search.finalKHint'), 1, Math.min(50, number(draft.top_k) || 50))}
          {selectField('rerank', t('admin.identities.search.rerankLabel'), t('admin.identities.search.rerankHint'), standard, onOff)}
          {numberField('min_score', t('admin.identities.search.minScoreLabel'), draft.rerank === 'false' ? t('admin.identities.search.minScoreNeedsRerank') : t('admin.identities.search.minScoreHint'), 0, 1, { step: 'any', disabled: draft.rerank === 'false' })}
          {selectField('mode', t('admin.identities.search.modeLabel'), t('admin.identities.search.modeHint'), standard, <>
            <option value="hybrid">{t('admin.identities.search.mode.hybrid')}</option>
            <option value="semantic">{t('admin.identities.search.mode.semantic')}</option>
            <option value="lexical">{t('admin.identities.search.mode.lexical')}</option>
          </>)}
          {numberField('semantic_weight', t('admin.identities.search.semanticWeightLabel'), draft.mode === 'semantic' || draft.mode === 'lexical' ? t('admin.identities.search.semanticWeightNeedsHybrid') : t('admin.identities.search.semanticWeightHint'), 0, 1, { step: 'any', disabled: draft.mode === 'semantic' || draft.mode === 'lexical' })}
          {selectField('dedupe', t('admin.identities.search.dedupeLabel'), t('admin.identities.search.dedupeHint'), standard, <>
            <option value="document">{t('admin.identities.search.on')}</option>
            <option value="none">{t('admin.identities.search.off')}</option>
          </>)}
          {numberField('max_chars_per_hit', t('admin.identities.search.maxCharsLabel'), t('admin.identities.search.maxCharsHint'), 50, 10000)}
          {selectField('snippet', t('admin.identities.search.snippetLabel'), t('admin.identities.search.snippetHint'), standard, onOff)}
          {numberField('timeout_ms', t('admin.identities.search.timeoutLabel'), t('admin.identities.search.timeoutHint'), 100, 10000)}
        </div>
      </fieldset>

      <fieldset>
        <legend className="text-sm font-medium text-slate-700">{t('admin.identities.search.filtersLegend')}</legend>
        <p className="mt-1 text-xs text-slate-400">{t('admin.identities.search.filtersHint')}</p>
        <div className="mt-3 grid gap-4 sm:grid-cols-2">
          <Field label={t('admin.identities.search.tagsLabel')} hint={t('admin.identities.search.tagsHint')}>
            <textarea className={inputClass} rows={3} value={draft.tags} onChange={event => set('tags', event.target.value)} />
          </Field>
          {textField('document_type', t('admin.identities.search.documentTypeLabel'), t('admin.identities.search.documentTypeHint'), 255)}
          {textField('language', t('admin.identities.search.languageLabel'), t('admin.identities.search.languageHint'), 255)}
          {textField('source', t('admin.identities.search.sourceLabel'), t('admin.identities.search.sourceHint'), 2000)}
        </div>
      </fieldset>

      <div>
        <label className="flex items-center gap-2 text-sm font-medium text-slate-700">
          <input type="checkbox" checked={logQuestions} aria-describedby="identity-log-questions-hint" onChange={event => setLogQuestions(event.target.checked)} />{t('admin.identities.search.logLabel')}
        </label>
        <p id="identity-log-questions-hint" className="mt-1 pl-5 text-xs text-[var(--muted)]">{t('admin.identities.search.logHint')}</p>
      </div>

      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-100 pt-4">
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="submit" disabled={saving}>{saving ? t('admin.identities.authSaving') : t('admin.identities.authSave')}</Button>
      </div>
    </form>
  </Modal>;
}

/** What is set, for the list of identities. */
export function SearchSettingsInfo({ identity }: { identity: SearchSettings }) {
  const { t } = useI18n();
  const { filters, ...defaults } = identity.search_defaults ?? {};
  const names = [...Object.keys(defaults), ...Object.keys(filters ?? {})];
  return <>
    {names.length > 0 && <span>{t('admin.identities.search.defaultsInfo', { list: names.join(', ') })}</span>}
    {identity.rate_limit_per_minute && <span>{t('admin.identities.search.rateLimitInfo', { count: identity.rate_limit_per_minute })}</span>}
    {identity.log_search_questions && <span>{t('admin.identities.search.logInfo')}</span>}
  </>;
}
