'use client';

import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { Button } from '@/components/ui/button';
import { Badge, ConfirmDialog, inputClass } from '@/components/admin/admin-shared';
import { useI18n } from '@/i18n/provider';
import { backendText } from '@/i18n/backend';
import { portalError } from '@/lib/portal';
import {
  loadSpaceLlmAccess, removeSpaceLlmAccess, requestGlobalLlmAccess, saveSpaceLlmAccess, testSpaceLlmAccess, withdrawGlobalLlmAccess,
  type LlmAccessTestResult, type SpaceLlmAccess,
} from '@/lib/llm-access';
import { Notice } from './shared';

const EFFECTIVE_TONE = { own: 'emerald', global: 'emerald', none: 'amber' } as const;
const DEFAULT_TIMEOUT = 60;

/** LLM access of one knowledge space: own access, global request and the effective state. */
export function SpaceLlmAccessPanel({ collectionId }: { collectionId: string }) {
  const { t, locale } = useI18n();
  const [access, setAccess] = useState<SpaceLlmAccess | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  // Remounts the own-access form when its stored values change, so its fields follow the server.
  const [ownVersion, setOwnVersion] = useState(0);
  const load = useCallback(() => loadSpaceLlmAccess(collectionId)
    .then(value => { setAccess(value); setError(''); })
    .catch(err => setError(portalError(err, locale))), [collectionId, locale]);
  useEffect(() => { void load(); }, [load]);
  const apply = (value: SpaceLlmAccess, message = '') => { setAccess(value); setError(''); setNotice(message); };
  const applyOwn = (value: SpaceLlmAccess, message?: string) => { apply(value, message); setOwnVersion(v => v + 1); };
  const fail = (message: string) => { setError(message); setNotice(''); };

  return <section className="portal-panel" aria-labelledby="space-llm-title">
    <header className="portal-section-heading"><h2 id="space-llm-title">{t('portal.llmAccess.title')}</h2></header>
    <div className="grid gap-5 px-5 pb-5">
      {error && <Notice error action={() => void load()}>{error}</Notice>}
      {notice && <Notice>{notice}</Notice>}
      {access && <>
        <EffectiveState access={access} />
        <OwnAccessForm key={ownVersion} collectionId={collectionId} access={access} onChange={applyOwn} onError={fail} />
        <GlobalAccess collectionId={collectionId} access={access} onChange={apply} onError={fail} />
      </>}
    </div>
  </section>;
}

function EffectiveState({ access }: { access: SpaceLlmAccess }) {
  const { t, locale } = useI18n();
  return <div className="flex flex-wrap items-center gap-3 text-sm">
    <Badge tone={EFFECTIVE_TONE[access.effective]}>{t(`portal.llmAccess.effective.${access.effective}`)}</Badge>
    <span>{access.effective === 'own' ? t('portal.llmAccess.effectiveText.own', { model: access.own.model ?? '' }) : t(`portal.llmAccess.effectiveText.${access.effective}`)}</span>
    {access.own.enabled && access.own.problem && <p className="w-full text-amber-800">{t('portal.llmAccess.ownProblem', { reason: backendText(access.own.problem, locale) })}</p>}
  </div>;
}

type Change = (value: SpaceLlmAccess, message?: string) => void;

function OwnAccessForm({ collectionId, access, onChange, onError }: { collectionId: string; access: SpaceLlmAccess; onChange: Change; onError: (message: string) => void }) {
  const { t, locale } = useI18n();
  const own = access.own;
  const [enabled, setEnabled] = useState(own.configured ? own.enabled : true);
  const [baseUrl, setBaseUrl] = useState(own.base_url ?? '');
  const [model, setModel] = useState(own.model ?? '');
  const [apiKey, setApiKey] = useState('');
  const [timeout, setTimeoutValue] = useState(String(own.timeout_seconds || DEFAULT_TIMEOUT));
  const [temperature, setTemperature] = useState(own.temperature == null ? '' : String(own.temperature));
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [testResult, setTestResult] = useState<LlmAccessTestResult | null>(null);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    onError('');
    try {
      const key = apiKey.trim();
      const saved = await saveSpaceLlmAccess(collectionId, {
        enabled, base_url: baseUrl.trim(), model: model.trim(), timeout_seconds: Number(timeout),
        temperature: temperature.trim() === '' ? null : Number(temperature),
        ...(key ? { api_key: key } : {}),
      });
      onChange(saved, t('portal.llmAccess.saved'));
    } catch (err) {
      onError(portalError(err, locale));
      setBusy(false);
    }
  };
  const test = async () => {
    setBusy(true);
    onError('');
    setTestResult(null);
    try { setTestResult(await testSpaceLlmAccess(collectionId)); } catch (err) { onError(portalError(err, locale)); } finally { setBusy(false); }
  };

  return <form className="portal-form !mt-0" onSubmit={event => void save(event)} aria-labelledby="space-llm-own-title">
    <h3 id="space-llm-own-title" className="text-sm font-semibold text-[var(--ink-2)]">{t('portal.llmAccess.ownTitle')}</h3>
    <label className="portal-choice flex items-center gap-2"><input type="checkbox" role="switch" checked={enabled} onChange={event => setEnabled(event.target.checked)} />{t('portal.llmAccess.enabled')}</label>
    <label className="block">{t('portal.llmAccess.baseUrl')}
      <input type="url" required className={inputClass} value={baseUrl} onChange={event => setBaseUrl(event.target.value)} placeholder="https://llm.example.com/v1" />
      <span className="mt-2 block text-xs font-normal text-[var(--muted)]">{t('portal.llmAccess.baseUrlHint')}</span>
    </label>
    <label className="block">{t('portal.llmAccess.model')}
      <input required className={inputClass} value={model} onChange={event => setModel(event.target.value)} />
    </label>
    <label className="block">{t('portal.llmAccess.apiKey')}
      <input type="password" autoComplete="new-password" className={inputClass} value={apiKey} onChange={event => setApiKey(event.target.value)} placeholder={own.has_api_key ? t('portal.llmAccess.apiKeyStored') : ''} />
      <span className="mt-2 block text-xs font-normal text-[var(--muted)]">{t('portal.llmAccess.apiKeyHint')}</span>
    </label>
    <label className="block">{t('portal.llmAccess.timeout')}
      <input type="number" required min={5} max={600} step={1} className={inputClass} value={timeout} onChange={event => setTimeoutValue(event.target.value)} />
    </label>
    <label className="block">{t('portal.llmAccess.temperature')}
      <input type="number" min={0} max={2} step="any" className={inputClass} value={temperature} onChange={event => setTemperature(event.target.value)} />
      <span className="mt-2 block text-xs font-normal text-[var(--muted)]">{t('portal.llmAccess.temperatureHint')}</span>
    </label>
    {testResult && <Notice error={!testResult.ok}>{backendText(testResult.detail, locale)}{testResult.latency_ms != null && ` · ${t('portal.llmAccess.latency', { ms: testResult.latency_ms })}`}</Notice>}
    <div className="portal-form-actions !mt-0">
      <Button type="submit" disabled={busy}>{t('common.save')}</Button>
      {own.configured && <Button type="button" variant="outline" disabled={busy} onClick={() => void test()}>{t('portal.llmAccess.test')}</Button>}
      {own.configured && <Button type="button" variant="ghost" disabled={busy} onClick={() => setRemoving(true)}>{t('portal.llmAccess.remove')}</Button>}
    </div>
    {removing && <ConfirmDialog title={t('portal.llmAccess.removeTitle')} body={<p>{t('portal.llmAccess.removeBody')}</p>} confirmLabel={t('portal.llmAccess.remove')} onClose={() => setRemoving(false)}
      onConfirm={async () => { const value = await removeSpaceLlmAccess(collectionId); setRemoving(false); onChange(value, t('portal.llmAccess.removed')); }} />}
  </form>;
}

function GlobalAccess({ collectionId, access, onChange, onError }: { collectionId: string; access: SpaceLlmAccess; onChange: Change; onError: (message: string) => void }) {
  const { t, locale, formatDate } = useI18n();
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const status = access.global_status;
  const person = (name: string | null) => name ?? t('portal.llmAccess.unknownPerson');
  const day = (value: string | null) => value ? formatDate(value, { dateStyle: 'medium' }) : '–';
  const run = async (action: () => Promise<SpaceLlmAccess>, message: string) => {
    setBusy(true);
    onError('');
    try { onChange(await action(), message); setNote(''); } catch (err) { onError(portalError(err, locale)); } finally { setBusy(false); }
  };
  const canRequest = status === 'none' || status === 'denied' || status === 'revoked';
  return <div className="grid gap-3 text-sm" role="group" aria-labelledby="space-llm-global-title">
    <h3 id="space-llm-global-title" className="font-semibold text-[var(--ink-2)]">{t('portal.llmAccess.globalTitle')}</h3>
    <p>{status === 'none' ? t('portal.llmAccess.global.none') : t(`portal.llmAccess.global.${status}`, {
      requester: person(access.requested_by), requestedAt: day(access.requested_at), decider: person(access.decided_by), decidedAt: day(access.decided_at),
    })}</p>
    {access.request_note && status === 'requested' && <p className="text-[var(--muted)]">{t('portal.llmAccess.requestNote', { note: access.request_note })}</p>}
    {access.decision_note && status !== 'requested' && status !== 'none' && <p className="text-[var(--muted)]">{t('portal.llmAccess.decisionNote', { note: access.decision_note })}</p>}
    {canRequest && <div className="grid max-w-[760px] gap-3">
      <label className="block">{t('portal.llmAccess.noteLabel')}<input maxLength={500} className={inputClass} value={note} onChange={event => setNote(event.target.value)} /></label>
      <div><Button variant="outline" disabled={busy} onClick={() => void run(() => requestGlobalLlmAccess(collectionId, note.trim()), t('portal.llmAccess.requestedNotice'))}>{t('portal.llmAccess.request')}</Button></div>
    </div>}
    {status === 'requested' && <div><Button variant="outline" disabled={busy} onClick={() => void run(() => withdrawGlobalLlmAccess(collectionId), t('portal.llmAccess.withdrawnNotice'))}>{t('portal.llmAccess.withdraw')}</Button></div>}
  </div>;
}
