'use client';

import { useCallback, useEffect, useState } from 'react';
import { BrainCircuit, LoaderCircle, RefreshCw, RotateCcw, Save } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import { Badge, ConfirmDialog, ErrorNotice, Field, LoadingState, SectionCard, errorMessage, inputClass } from './admin-shared';
import { useI18n } from '@/i18n/provider';
import { backendText } from '@/i18n/backend';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

// ADR-0009: Administration › KI › Wissensgedächtnis -- the knowledge-memory
// settings (projected to Weave-Knowledge and Runtime) and its metrics.

type Mode = 'off' | 'extractive' | 'llm';
type MemoryConfig = {
  mode: Mode; llm_endpoint: string; debounce_seconds: number; max_documents_per_run: number;
  max_input_chars: number; managed: boolean; updated_at: string | null;
};
type CollectionMetrics = {
  collection: string; name: string; documents: number; summarized: number; summarized_llm: number;
  overview_generator: string | null; built_at: string | null; pending: boolean; building: boolean;
  last_run_at: string | null; last_duration_ms: number | null; last_error: string | null;
  llm_calls: number; llm_failures: number;
  cards?: number; cards_enabled?: boolean; cards_documents?: number; cards_documents_built?: number;
  cards_documents_failed?: number; cards_built_at?: string | null;
};
export type MemoryStatus = {
  mode: string; llm_endpoint: string; documents: number; summarized: number; summarized_llm: number;
  llm_calls: number; llm_failures: number; collections_total: number; collections_built: number;
  collections_pending: number; collections_building: number; last_run_at: string | null;
  // Optional: a Weave-Knowledge before the card metrics does not send them.
  cards?: number; collections_cards_enabled?: number; cards_documents?: number; cards_documents_built?: number;
  cards_documents_failed?: number;
  collections: CollectionMetrics[];
};

const PATH = '/api/v1/auth/admin/knowledge-memory';
const STATUS_PATH = '/api/v1/admin/knowledge-memory/status';
const REBUILD_PATH = '/api/v1/admin/knowledge-memory/rebuild';
const ENDPOINTS_PATH = '/api/v1/auth/admin/chat-provider/endpoints';
const MODES: Mode[] = ['off', 'extractive', 'llm'];
const MODE_TEXT = {
  off: { title: 'admin.memory.mode.off.title', description: 'admin.memory.mode.off.description' },
  extractive: { title: 'admin.memory.mode.extractive.title', description: 'admin.memory.mode.extractive.description' },
  llm: { title: 'admin.memory.mode.llm.title', description: 'admin.memory.mode.llm.description' },
} as const;

function formatDate(value: string | null): string {
  return value ? new Date(value).toLocaleString(INTL_LOCALE[activeLocale()]) : '–';
}

export function KnowledgeMemoryTab() {
  return <div className="space-y-6"><KnowledgeMemorySettingsCard /><KnowledgeMemoryMetricsCard /></div>;
}

function KnowledgeMemorySettingsCard() {
  const { t } = useI18n();
  const [config, setConfig] = useState<MemoryConfig | null>(null);
  const [endpoints, setEndpoints] = useState<{ id: string; name: string }[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    apiJson<MemoryConfig>(PATH).then(setConfig).catch(err => setError(errorMessage(err)));
    apiJson<{ items: { id?: string; name?: string; model: string }[] }>(ENDPOINTS_PATH)
      .then(value => setEndpoints(value.items.filter(item => item.id).map(item => ({ id: item.id as string, name: item.name || item.model }))))
      .catch(() => setEndpoints([]));
  }, []);

  if (!config) return <SectionCard title={t('admin.memory.title')} description={t('admin.memory.description')}><ErrorNotice message={error} /><LoadingState /></SectionCard>;
  const set = (patch: Partial<MemoryConfig>) => setConfig({ ...config, ...patch });
  const save = async () => {
    setSaving(true); setError(null); setMessage('');
    try {
      const next = await apiJson<MemoryConfig>(PATH, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
        mode: config.mode, llm_endpoint: config.llm_endpoint, debounce_seconds: config.debounce_seconds,
        max_documents_per_run: config.max_documents_per_run, max_input_chars: config.max_input_chars,
      }) });
      setConfig(next); setMessage(t('admin.memory.saved'));
    } catch (err) { setError(errorMessage(err)); } finally { setSaving(false); }
  };

  return <SectionCard title={t('admin.memory.title')} description={t('admin.memory.description')}>
    <ErrorNotice message={error} />
    <div className="space-y-6">
      {!config.managed && <p className="rounded-lg bg-amber-50 px-4 py-3 text-sm text-amber-800">{t('admin.memory.unmanaged')}</p>}
      <fieldset>
        <legend className="text-[13px] font-semibold text-[var(--ink-2)]">{t('admin.memory.mode.label')}</legend>
        <div className="mt-2 grid gap-3 lg:grid-cols-3">
          {MODES.map(mode => (
            <label key={mode} className={`cursor-pointer rounded-xl border p-4 ${config.mode === mode ? 'border-emerald-600 bg-emerald-50/50' : 'border-slate-200'}`}>
              <span className="flex items-center gap-2 font-semibold text-slate-950">
                <input type="radio" name="memory-mode" value={mode} checked={config.mode === mode} onChange={() => set({ mode })} />
                {t(MODE_TEXT[mode].title)}
              </span>
              <span className="mt-1 block text-sm text-slate-500">{t(MODE_TEXT[mode].description)}</span>
            </label>
          ))}
        </div>
      </fieldset>
      <div className="grid gap-4 lg:grid-cols-2">
        <Field label={t('admin.memory.field.endpoint.label')} hint={t('admin.memory.field.endpoint.hint')}>
          <select className={inputClass} value={config.llm_endpoint} onChange={e => set({ llm_endpoint: e.target.value })} disabled={config.mode !== 'llm'}>
            <option value="default">{t('admin.memory.field.endpoint.default')}</option>
            {endpoints.filter(item => item.id !== 'default').map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </Field>
        <Field label={t('admin.memory.field.debounce.label')} hint={t('admin.memory.field.debounce.hint')}>
          <input className={inputClass} type="number" min={10} max={86400} value={config.debounce_seconds} onChange={e => set({ debounce_seconds: Number(e.target.value) })} />
        </Field>
        <Field label={t('admin.memory.field.batch.label')} hint={t('admin.memory.field.batch.hint')}>
          <input className={inputClass} type="number" min={1} max={500} value={config.max_documents_per_run} onChange={e => set({ max_documents_per_run: Number(e.target.value) })} />
        </Field>
        <Field label={t('admin.memory.field.input.label')} hint={t('admin.memory.field.input.hint')}>
          <input className={inputClass} type="number" min={1000} max={200000} step={1000} value={config.max_input_chars} onChange={e => set({ max_input_chars: Number(e.target.value) })} disabled={config.mode !== 'llm'} />
        </Field>
      </div>
      <div className="flex items-center gap-3 border-t border-slate-100 pt-4">
        <Button onClick={save} disabled={saving}>{saving ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}{t('common.save')}</Button>
        <span role="status" className="text-sm text-slate-600">{message}</span>
      </div>
    </div>
  </SectionCard>;
}

function Metric({ label, value, hint }: { label: string; value: string | number; hint?: string }) {
  return <div className="rounded-xl border border-slate-200 p-4">
    <p className="text-xs font-semibold uppercase tracking-wide text-slate-500">{label}</p>
    <p className="mt-1 text-2xl font-semibold text-slate-950">{value}</p>
    {hint && <p className="mt-0.5 text-xs text-slate-500">{hint}</p>}
  </div>;
}

/** Knowledge cards (ADR-0009 §13) per knowledge space, from the same status as the memory metrics. */
function KnowledgeCardsMetrics({ status }: { status: MemoryStatus }) {
  const { t } = useI18n();
  if (status.collections_cards_enabled === undefined) return null;
  const { cards = 0, cards_documents: documents = 0, cards_documents_built: built = 0, cards_documents_failed: failed = 0 } = status;
  return <section className="space-y-4 border-t border-slate-100 pt-6">
    <div>
      <h3 className="font-semibold text-slate-950">{t('admin.memory.cards.title')}</h3>
      <p className="mt-1 text-sm text-slate-500">{t('admin.memory.cards.description')}</p>
    </div>
    {status.mode !== 'llm' && <p className="rounded-lg bg-amber-50 px-4 py-3 text-sm text-amber-800">{t('admin.memory.cards.needsLlm')}</p>}
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
      <Metric label={t('admin.memory.cards.total')} value={cards} hint={t('admin.memory.cards.totalHint', { documents: built })} />
      <Metric label={t('admin.memory.metrics.coverage')} value={`${documents ? Math.round((built / documents) * 100) : 0} %`} hint={t('admin.memory.cards.coverageHint', { built, documents })} />
      <Metric label={t('admin.memory.cards.spaces')} value={`${status.collections_cards_enabled} / ${status.collections_total}`} hint={t('admin.memory.cards.spacesHint')} />
      <Metric label={t('admin.memory.cards.failed')} value={failed} hint={t('admin.memory.cards.failedHint', { waiting: Math.max(0, documents - built - failed) })} />
    </div>
    {status.collections.length > 0 && <div className="overflow-x-auto">
      <table className="w-full text-left text-sm" aria-label={t('admin.memory.cards.title')}>
        <thead className="text-xs uppercase tracking-wide text-slate-500">
          <tr>
            <th className="py-2 pr-4">{t('admin.memory.metrics.col.space')}</th>
            <th className="py-2 pr-4">{t('admin.memory.cards.col.state')}</th>
            <th className="py-2 pr-4">{t('admin.memory.cards.total')}</th>
            <th className="py-2 pr-4">{t('admin.memory.metrics.col.documents')}</th>
            <th className="py-2 pr-4">{t('admin.memory.cards.failed')}</th>
            <th className="py-2">{t('admin.memory.cards.col.builtAt')}</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {status.collections.map(item => (
            <tr key={item.collection}>
              <td className="py-2 pr-4 font-medium text-slate-950">{item.name}</td>
              <td className="py-2 pr-4"><Badge tone={item.cards_enabled ? 'emerald' : 'slate'}>{t(item.cards_enabled ? 'admin.memory.cards.on' : 'admin.memory.cards.off')}</Badge></td>
              <td className="py-2 pr-4">{item.cards ?? 0}</td>
              <td className="py-2 pr-4">{item.cards_enabled ? t('admin.memory.metrics.summarizedOf', { summarized: item.cards_documents_built ?? 0, documents: item.cards_documents ?? 0 }) : '–'}</td>
              <td className="py-2 pr-4">{item.cards_enabled ? item.cards_documents_failed ?? 0 : '–'}</td>
              <td className="py-2">{formatDate(item.cards_built_at ?? null)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>}
  </section>;
}

export function KnowledgeMemoryMetricsCard() {
  const { t } = useI18n();
  const [status, setStatus] = useState<MemoryStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  // Rebuild of one knowledge space: `retry` redoes only what is not
  // LLM-built yet (failed calls, extractive leftovers), `full` everything.
  const [spaceTarget, setSpaceTarget] = useState<CollectionMetrics | null>(null);
  const [spaceScope, setSpaceScope] = useState<'retry' | 'full'>('retry');
  const llmMode = status?.mode === 'llm';
  const openSpaceRebuild = (item: CollectionMetrics) => {
    setSpaceScope(llmMode ? 'retry' : 'full');
    setSpaceTarget(item);
  };

  const fetchStatus = useCallback(
    () => apiJson<MemoryStatus>(STATUS_PATH).then(setStatus).catch(err => setError(errorMessage(err))),
    [],
  );
  useEffect(() => { fetchStatus(); }, [fetchStatus]);
  const load = () => {
    setLoading(true); setError(null);
    fetchStatus().finally(() => setLoading(false));
  };

  const coverage = status && status.documents ? Math.round((status.summarized / status.documents) * 100) : 0;
  const actions = <>
    <Button variant="outline" onClick={load} disabled={loading}>{loading ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}{t('admin.memory.metrics.refresh')}</Button>
    <Button variant="outline" onClick={() => setConfirming(true)}><BrainCircuit className="h-4 w-4" />{t('admin.memory.rebuild.title')}</Button>
  </>;

  return <SectionCard title={t('admin.memory.metrics.title')} description={t('admin.memory.metrics.description')} actions={actions}>
    <ErrorNotice message={error} />
    {notice && <p role="status" className="mb-4 text-sm text-slate-600">{notice}</p>}
    {!status && !error && <LoadingState />}
    {status && <div className="space-y-6">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Metric label={t('admin.memory.metrics.coverage')} value={`${coverage} %`} hint={t('admin.memory.metrics.coverageHint', { summarized: status.summarized, documents: status.documents })} />
        <Metric label={t('admin.memory.metrics.spaces')} value={`${status.collections_built} / ${status.collections_total}`} hint={t('admin.memory.metrics.spacesHint', { pending: status.collections_pending, building: status.collections_building })} />
        <Metric label={t('admin.memory.metrics.llm')} value={status.summarized_llm} hint={t('admin.memory.metrics.llmHint', { extractive: status.summarized - status.summarized_llm })} />
        <Metric label={t('admin.memory.metrics.calls')} value={status.llm_calls} hint={t('admin.memory.metrics.callsHint', { failures: status.llm_failures })} />
      </div>
      <p className="text-xs text-slate-500">{t('admin.memory.metrics.effective', { mode: t(MODE_TEXT[MODES.includes(status.mode as Mode) ? status.mode as Mode : 'off'].title), lastRun: formatDate(status.last_run_at) })}</p>
      {status.collections.length === 0 ? <p className="text-sm text-slate-500">{t('admin.memory.metrics.empty')}</p> : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="py-2 pr-4">{t('admin.memory.metrics.col.space')}</th>
                <th className="py-2 pr-4">{t('admin.memory.metrics.col.documents')}</th>
                <th className="py-2 pr-4">{t('admin.memory.metrics.col.overview')}</th>
                <th className="py-2 pr-4">{t('admin.memory.metrics.col.lastRun')}</th>
                <th className="py-2 pr-4">{t('admin.memory.metrics.col.calls')}</th>
                <th className="py-2"><span className="sr-only">{t('admin.memory.metrics.col.actions')}</span></th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {status.collections.map(item => (
                <tr key={item.collection}>
                  <td className="py-2 pr-4 font-medium text-slate-950">{item.name}</td>
                  <td className="py-2 pr-4">{t('admin.memory.metrics.summarizedOf', { summarized: item.summarized, documents: item.documents })}</td>
                  <td className="py-2 pr-4">
                    {item.building ? <Badge tone="amber">{t('admin.memory.state.building')}</Badge>
                      : item.pending ? <Badge tone="amber">{t('admin.memory.state.pending')}</Badge>
                        : item.built_at ? <Badge tone="emerald">{item.overview_generator === 'llm' ? t('admin.memory.state.llm') : t('admin.memory.state.extractive')}</Badge>
                          : <Badge tone="slate">{t('admin.memory.state.none')}</Badge>}
                  </td>
                  <td className="py-2 pr-4">
                    {formatDate(item.last_run_at)}{item.last_duration_ms !== null && ` · ${(item.last_duration_ms / 1000).toFixed(1)} s`}
                    {item.last_error && <span className="mt-0.5 block text-xs text-red-600">{backendText(item.last_error)}</span>}
                  </td>
                  <td className="py-2 pr-4">{t('admin.memory.metrics.callsCell', { calls: item.llm_calls, failures: item.llm_failures })}</td>
                  <td className="py-2 text-right">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => openSpaceRebuild(item)}
                      disabled={item.building}
                      aria-label={t('admin.memory.rebuildSpace.aria', { name: item.name })}
                      title={item.building ? t('admin.memory.rebuildSpace.busy') : undefined}
                    >
                      <RotateCcw className="h-4 w-4" />{t('admin.memory.rebuildSpace.button')}
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <KnowledgeCardsMetrics status={status} />
    </div>}
    {spaceTarget && (
      <ConfirmDialog
        title={t('admin.memory.rebuildSpace.title', { name: spaceTarget.name })}
        body={<fieldset className="space-y-3">
          <legend className="sr-only">{t('admin.memory.rebuildSpace.scopeLabel')}</legend>
          {(['retry', 'full'] as const).map(scope => (
            <label key={scope} className={`block rounded-lg border p-3 ${spaceScope === scope ? 'border-emerald-600 bg-emerald-50/50' : 'border-slate-200'} ${scope === 'retry' && !llmMode ? 'opacity-60' : 'cursor-pointer'}`}>
              <span className="flex items-center gap-2 font-semibold text-slate-950">
                <input
                  type="radio"
                  name="memory-space-scope"
                  value={scope}
                  checked={spaceScope === scope}
                  disabled={scope === 'retry' && !llmMode}
                  onChange={() => setSpaceScope(scope)}
                />
                {t(`admin.memory.rebuildSpace.${scope}.title`)}
              </span>
              <span className="mt-1 block text-sm text-slate-500">
                {scope === 'retry'
                  ? t(llmMode ? 'admin.memory.rebuildSpace.retry.description' : 'admin.memory.rebuildSpace.retry.needsLlm')
                  : t('admin.memory.rebuildSpace.full.description', { documents: spaceTarget.documents })}
              </span>
            </label>
          ))}
        </fieldset>}
        confirmLabel={t(`admin.memory.rebuildSpace.${spaceScope}.confirmLabel`)}
        onClose={() => setSpaceTarget(null)}
        onConfirm={async () => {
          const result = await apiJson<{ queued: number; busy?: string[] }>(REBUILD_PATH, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ collection: spaceTarget.collection, full: spaceScope === 'full' }),
          });
          setNotice(result.busy?.includes(spaceTarget.collection)
            ? t('admin.memory.rebuildSpace.busyNotice', { name: spaceTarget.name })
            : result.queued > 0
              ? t(`admin.memory.rebuildSpace.${spaceScope}.started`, { name: spaceTarget.name })
              : t('admin.memory.rebuildSpace.nothing', { name: spaceTarget.name }));
          setSpaceTarget(null);
          load();
        }}
      />
    )}
    {confirming && (
      <ConfirmDialog
        title={t('admin.memory.rebuild.title')}
        body={<p>{t('admin.memory.rebuild.confirmBody')}</p>}
        confirmLabel={t('admin.memory.rebuild.confirmLabel')}
        onClose={() => setConfirming(false)}
        onConfirm={async () => {
          const result = await apiJson<{ queued: number; busy?: string[] }>(REBUILD_PATH, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
          const started = t('admin.memory.rebuild.started', { count: result.queued });
          setNotice(result.busy?.length ? `${started} ${t('admin.memory.rebuild.busy', { count: result.busy.length })}` : started);
          setConfirming(false);
          load();
        }}
      />
    )}
  </SectionCard>;
}
