'use client';

import { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { CheckCircle2, Database, LoaderCircle, RefreshCw, RotateCcw, Save } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/api';
import { useVisiblePolling } from '@/lib/data-cache';
import { ConfirmDialog, ErrorNotice, Field, LoadingState, SectionCard, errorMessage, inputClass } from './admin-shared';
import { useI18n } from '@/i18n/provider';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

type Config = {
  embedding_provider: string; embedding_base_url: string; embedding_model: string; embedding_dimension: number;
  embedding_batch_size: number; embedding_has_api_key: boolean; embedding_key_source: string; rerank_provider: string; rerank_base_url: string;
  rerank_model: string; rerank_max_documents: number; rerank_batch_size: number; rerank_threads: number;
  rerank_has_api_key: boolean; rerank_key_source: string; semantic_weight: number; lexical_weight: number; updated_at: string | null;
  /** Central hit-count defaults for searches without their own values; null = the retrieval service's own default. */
  search_top_k?: number | null; search_final_k?: number | null;
  reindex_started?: boolean; reindex_error?: string | null;
};
const PATH = '/api/v1/auth/admin/retrieval-provider';

export function RetrievalProviderTab() {
  const { t } = useI18n();
  const [config, setConfig] = useState<Config | null>(null);
  const [initialEmbedding, setInitialEmbedding] = useState<Pick<Config, 'embedding_provider' | 'embedding_base_url' | 'embedding_model' | 'embedding_dimension' | 'embedding_batch_size'> | null>(null);
  const [embeddingKey, setEmbeddingKey] = useState('');
  const [rerankKey, setRerankKey] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirmEmbedding, setConfirmEmbedding] = useState(false);
  // Bumped after a save so the guided embedding change re-reads its status at once.
  const [flowSignal, setFlowSignal] = useState(0);
  useEffect(() => { apiJson<Config>(PATH).then(value => { setConfig(value); setInitialEmbedding(value); }).catch(err => setError(errorMessage(err))); }, []);
  if (!config) return <SectionCard title={t('admin.retrieval.title')} description={t('admin.retrieval.description')}><ErrorNotice message={error} /><LoadingState label={t('admin.retrieval.loading')} /></SectionCard>;
  const set = (patch: Partial<Config>) => setConfig({ ...config, ...patch });
  const embeddingChanged = initialEmbedding !== null && (
    initialEmbedding.embedding_provider !== config.embedding_provider ||
    initialEmbedding.embedding_base_url !== config.embedding_base_url ||
    initialEmbedding.embedding_model !== config.embedding_model ||
    initialEmbedding.embedding_dimension !== config.embedding_dimension ||
    initialEmbedding.embedding_batch_size !== config.embedding_batch_size
  );
  // Throws for the confirm dialog (which shows the error itself); the plain save reports below the form.
  const persist = async (confirmReindex: boolean) => {
    setError(null); setMessage('');
    const next = await apiJson<Config>(PATH, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
      embedding_provider: config.embedding_provider,
      embedding_base_url: config.embedding_base_url,
      embedding_model: config.embedding_model,
      embedding_dimension: config.embedding_dimension,
      embedding_batch_size: config.embedding_batch_size,
      embedding_api_key: embeddingKey || null,
      rerank_provider: config.rerank_provider,
      rerank_base_url: config.rerank_base_url,
      rerank_model: config.rerank_model,
      rerank_max_documents: config.rerank_max_documents,
      rerank_batch_size: config.rerank_batch_size,
      rerank_threads: config.rerank_threads,
      rerank_api_key: rerankKey || null,
      semantic_weight: config.semantic_weight,
      lexical_weight: config.lexical_weight,
      search_top_k: config.search_top_k ?? null,
      search_final_k: config.search_final_k ?? null,
      confirm_reindex: confirmReindex,
    }) });
    setConfig(next); setInitialEmbedding(next); setEmbeddingKey(''); setRerankKey('');
    // Saved even when the re-embedding could not start: the guided flow below offers to start it.
    if (next.reindex_error) setError(next.reindex_error);
    setMessage(next.reindex_started ? t('admin.retrieval.saved.reindexStarted') : t('admin.retrieval.saved.plain'));
    setFlowSignal(value => value + 1);
  };
  const save = async () => {
    if (embeddingChanged) { setConfirmEmbedding(true); return; }
    setSaving(true);
    try { await persist(false); } catch (err) { setError(errorMessage(err)); } finally { setSaving(false); }
  };
  const semanticPercent = Math.round(config.semantic_weight * 100);
  // Empty input = null = the retrieval service's own default.
  // final_k alone would be clamped by Retrieval to its (here invisible) env top_k, so it requires top_k.
  const hitsError = config.search_final_k == null ? undefined
    : config.search_top_k == null ? t('admin.retrieval.hits.finalNeedsTop')
    : config.search_final_k > config.search_top_k ? t('admin.retrieval.hits.finalAboveTop') : undefined;
  const hitsInvalid = hitsError !== undefined;
  // Soft check: the reranker rejects more than rerank_max_documents candidates and search then silently skips reranking.
  const topKAboveRerank = config.rerank_provider === 'api' && config.search_top_k != null && config.search_top_k > config.rerank_max_documents;
  const hitCount = (value: string) => (value.trim() === '' ? null : Math.max(1, Math.min(200, Math.trunc(Number(value)) || 1)));
  // The re-embedding after a model change is guided right below the form
  // (EmbeddingChangeSection); the release rebuild stays under /admin/betrieb
  // (Werkzeuge, IndexMaintenanceSection).
  return <div className="space-y-6"><SectionCard title={t('admin.retrieval.title')} description={t('admin.retrieval.description')}>
    <ErrorNotice message={error} />
    <div className="space-y-6">
      <div><h3 className="font-semibold text-slate-950">{t('admin.retrieval.hybrid.title')}</h3><p className="mt-1 text-sm text-slate-500">{t('admin.retrieval.hybrid.description')}</p><label className="mt-4 block text-sm font-medium text-slate-700">{t('admin.retrieval.hybrid.semanticLabel', { percent: semanticPercent })} <input className="mt-2 w-full accent-emerald-700" type="range" min="0" max="100" value={semanticPercent} onChange={e => { const value = Number(e.target.value) / 100; set({ semantic_weight: value, lexical_weight: 1 - value }); }} /></label><div className="mt-1 flex justify-between text-xs text-slate-500"><span>{t('admin.retrieval.hybrid.lexicalLabel', { percent: Math.round(config.lexical_weight * 100) })}</span><span>{t('admin.retrieval.hybrid.semanticLabel', { percent: semanticPercent })}</span></div></div>
      <div><h3 className="font-semibold text-slate-950">{t('admin.retrieval.hits.title')}</h3><p className="mt-1 text-sm text-slate-500">{t('admin.retrieval.hits.description')}</p><div className="mt-4 grid gap-4 sm:grid-cols-2"><Field label={t('admin.retrieval.hits.topK')} hint={topKAboveRerank ? t('admin.retrieval.hits.topKAboveRerank', { max: config.rerank_max_documents }) : undefined}><input className={inputClass} type="number" min={1} max={200} value={config.search_top_k ?? ''} placeholder={t('admin.retrieval.hits.serviceDefault')} onChange={e => set({ search_top_k: hitCount(e.target.value) })} /></Field><Field label={t('admin.retrieval.hits.finalK')} error={hitsError}><input className={inputClass} type="number" min={1} max={config.search_top_k ?? 200} value={config.search_final_k ?? ''} placeholder={t('admin.retrieval.hits.serviceDefault')} onChange={e => set({ search_final_k: hitCount(e.target.value) })} /></Field></div></div>
      <div className="grid gap-4 lg:grid-cols-2"><Field label={t('admin.retrieval.field.embeddingProvider.label')}><select className={inputClass} value={config.embedding_provider} onChange={e => set({ embedding_provider: e.target.value })}><option value="fake">{t('admin.retrieval.field.embeddingProvider.optionFake')}</option><option value="openai">{t('admin.retrieval.field.embeddingProvider.optionOpenai')}</option></select></Field><Field label={t('admin.retrieval.field.embeddingModel')}><input className={inputClass} value={config.embedding_model} onChange={e => set({ embedding_model: e.target.value })} /></Field><Field label={t('admin.retrieval.field.embeddingEndpoint')}><input className={inputClass} type="url" value={config.embedding_base_url} onChange={e => set({ embedding_base_url: e.target.value })} placeholder="http://weave-embeddings:8000" /></Field><Field label={t('admin.retrieval.field.dimension')} hint={t('admin.retrieval.field.dimensionLocked')}><input className={inputClass} type="number" min={1} value={config.embedding_dimension} disabled readOnly /></Field><Field label={t('admin.retrieval.field.embeddingApiKey', { source: config.embedding_key_source })} error={config.embedding_key_source === 'unreadable' ? t('admin.retrieval.field.apiKey.unreadable') : undefined}><input className={inputClass} type="password" value={embeddingKey} onChange={e => setEmbeddingKey(e.target.value)} placeholder={config.embedding_has_api_key ? t('admin.retrieval.field.apiKey.placeholderKeep') : t('common.optional')} /></Field></div>
      <div className="grid gap-4 lg:grid-cols-2"><Field label={t('admin.retrieval.field.rerankProvider.label')}><select className={inputClass} value={config.rerank_provider} onChange={e => set({ rerank_provider: e.target.value })}><option value="none">{t('admin.retrieval.field.rerankProvider.optionOff')}</option><option value="api">{t('admin.retrieval.field.rerankProvider.optionApi')}</option><option value="fake">{t('admin.retrieval.field.rerankProvider.optionFake')}</option></select></Field><Field label={t('admin.retrieval.field.rerankModel')}><input className={inputClass} value={config.rerank_model} onChange={e => set({ rerank_model: e.target.value })} disabled={config.rerank_provider === 'none'} /></Field><Field label={t('admin.retrieval.field.rerankEndpoint')}><input className={inputClass} type="url" value={config.rerank_base_url} onChange={e => set({ rerank_base_url: e.target.value })} disabled={config.rerank_provider === 'none'} placeholder="http://weave-reranker:8000" /></Field><Field label={t('admin.retrieval.field.rerankApiKey', { source: config.rerank_key_source })} error={config.rerank_key_source === 'unreadable' && config.rerank_provider !== 'none' ? t('admin.retrieval.field.apiKey.unreadable') : undefined}><input className={inputClass} type="password" value={rerankKey} onChange={e => setRerankKey(e.target.value)} disabled={config.rerank_provider === 'none'} placeholder={config.rerank_has_api_key ? t('admin.retrieval.field.apiKey.placeholderKeep') : t('common.optional')} /></Field><Field label={t('admin.retrieval.field.maxCandidates')}><input className={inputClass} type="number" min={1} value={config.rerank_max_documents} onChange={e => set({ rerank_max_documents: Number(e.target.value) })} disabled={config.rerank_provider === 'none'} /></Field></div>
      <div className="flex items-center gap-3 border-t border-slate-100 pt-4"><Button onClick={save} disabled={saving || hitsInvalid}>{saving ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}{t('common.save')}</Button><span role="status" className="text-sm text-slate-600">{message}</span></div>
      <p className="text-xs text-slate-500">{t('admin.retrieval.footerNote')}</p>
    </div>
    {confirmEmbedding && (
      <ConfirmDialog
        title={t('admin.retrieval.embeddingChange.confirmTitle')}
        body={<p>{t('admin.retrieval.embeddingChange.confirmBody')}</p>}
        confirmLabel={t('admin.retrieval.embeddingChange.confirmLabel')}
        onClose={() => setConfirmEmbedding(false)}
        onConfirm={async () => { await persist(true); setConfirmEmbedding(false); }}
      />
    )}
  </SectionCard>
  <EmbeddingChangeSection signal={flowSignal} />
  </div>;
}

// --- Embedding-Wechsel ----------------------------------------------------
//
// The guided order after a provider/model change: ① save (the backend starts
// the re-embedding), ② the re-embedding of every chunk and card, counted by
// Weave-Knowledge from the data, ③ the knowledge memory (summaries have no
// vectors; cards are re-embedded in ②, a memory catching up after a failed
// card is shown), ④ done once nothing is left on another model. Each step
// is active only once the one before it is complete.

const REINDEX_PATH = '/api/v1/admin/retrieval-provider/reindex';
const REINDEX_STATUS_PATH = '/api/v1/admin/retrieval-provider/reindex-status';
const MEMORY_STATUS_PATH = '/api/v1/admin/knowledge-memory/status';
const STATUS_POLL_MS = 3000;
// Both status calls count against Ingest's shared per-client rate limit
// (60/min), and a re-embed can run for hours: poll gently, and read the
// memory only once the vectors are done (step 3 needs it no earlier).
const FLOW_POLL_MS = 10_000;

type RunPhase = 'idle' | 'queued' | 'running' | 'stalled' | 'done';
type ReindexRun = {
  phase: RunPhase; only_stale: boolean; model: string | null; total: number; processed: number; failed: number;
  error?: string | null;
};
type ReindexStatus = {
  total: number; by_status: Record<string, number>; newest_updated_at: string | null;
  /** Counted by Weave-Knowledge; absent (null) from an older Knowledge. */
  model?: string | null; documents_stale?: number | null;
  chunks_total?: number | null; chunks_current?: number | null; cards_total?: number | null; cards_current?: number | null;
  cards_stale_by_collection?: Record<string, number>;
  /** false: provider/endpoint changed since the last complete full run (invisible in the counts). */
  full_run_current?: boolean | null;
  run?: ReindexRun | null;
};
type MemorySummary = {
  mode: string; collections_pending: number; collections_building: number; collections: { collection: string; name: string }[];
};

/** A run counts as blocking only while it embeds with the configured model; one on a replaced model is superseded by the next start. */
function blockingRun(status: ReindexStatus | null): boolean {
  const run = status?.run;
  if (!run) return false;
  if (run.phase === 'queued') return true;
  return run.phase === 'running' && (!run.model || !status?.model || run.model === status.model);
}

function vectorsComplete(status: ReindexStatus | null): boolean {
  if (!status || status.chunks_total == null || !status.run) return false;
  const run = status.run;
  return run.phase !== 'queued' && run.phase !== 'running' && run.phase !== 'stalled'
    && !run.error && !(run.phase === 'done' && run.failed > 0)
    && status.full_run_current !== false
    && (status.documents_stale ?? 0) === 0
    && status.chunks_current === status.chunks_total && status.cards_current === (status.cards_total ?? 0);
}

function StepBadge({ index, state }: { index: number; state: 'done' | 'active' | 'waiting' }) {
  if (state === 'done') return <CheckCircle2 aria-hidden className="h-6 w-6 shrink-0 text-emerald-600" />;
  return <span aria-hidden className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-xs font-semibold ${state === 'active' ? 'bg-emerald-700 text-white' : 'bg-slate-200 text-slate-500'}`}>{index}</span>;
}

function Progress({ label, current, total }: { label: string; current: number; total: number }) {
  const percent = total > 0 ? Math.round((current / total) * 100) : 100;
  return <div>
    <div className="flex justify-between text-sm text-slate-700"><span>{label}</span><span>{current.toLocaleString(INTL_LOCALE[activeLocale()])} / {total.toLocaleString(INTL_LOCALE[activeLocale()])}</span></div>
    <div role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={total} aria-valuenow={current} className="mt-1 h-2 overflow-hidden rounded-full bg-slate-100"><div className="h-full bg-emerald-600" style={{ width: `${percent}%` }} /></div>
  </div>;
}

export function EmbeddingChangeSection({ signal = 0 }: { signal?: number }) {
  const { t } = useI18n();
  const [status, setStatus] = useState<ReindexStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [memory, setMemory] = useState<MemorySummary | null>(null);
  const [memoryError, setMemoryError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [confirmAll, setConfirmAll] = useState(false);

  // `withMemory`: also on (re)load, for the space names; polls read it only once the vectors are done.
  const load = useCallback((withMemory = false) => {
    apiJson<ReindexStatus>(REINDEX_STATUS_PATH).then(value => {
      setStatus(value); setStatusError(null);
      if (!withMemory && !vectorsComplete(value)) return;
      apiJson<MemorySummary>(MEMORY_STATUS_PATH).then(next => { setMemory(next); setMemoryError(null); }).catch(err => { setMemory(null); setMemoryError(errorMessage(err)); });
    }).catch(err => setStatusError(errorMessage(err)));
  }, []);
  const poll = useCallback(() => load(), [load]);
  useEffect(() => { load(true); }, [load, signal]);

  const phase: RunPhase = status?.run?.phase ?? 'idle';
  const active = phase === 'queued' || phase === 'running';
  const blocking = blockingRun(status);
  const vectorsDone = vectorsComplete(status);
  // Pending collections only get built while the memory is on; in mode 'off' they stay pending for good.
  const memoryBusy = memory && memory.mode !== 'off' ? memory.collections_pending + memory.collections_building : 0;
  const memoryKnown = memory !== null && !memoryError;
  const memoryDone = vectorsDone && memoryKnown && memoryBusy === 0;
  useVisiblePolling(poll, active || (vectorsDone && memoryBusy > 0) ? FLOW_POLL_MS : null);

  const start = async (onlyStale: boolean) => {
    setNotice(null); setActionError(null); setStarting(true);
    try {
      await apiJson<{ started: boolean }>(REINDEX_PATH, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ only_stale: onlyStale }) });
      setNotice(t('admin.retrieval.flow.started'));
      load();
    } finally { setStarting(false); }
  };
  const startNow = (onlyStale: boolean) => () => start(onlyStale).catch(err => setActionError(errorMessage(err)));

  const counted = status != null && status.chunks_total != null && status.run != null;
  const run = status?.run;
  const stale = status?.documents_stale ?? 0;
  const failedRun = phase === 'done' && (run?.failed ?? 0) > 0;
  const providerChanged = counted && !active && status.full_run_current === false;
  const chunksTotal = status?.chunks_total ?? 0;
  const cardsTotal = status?.cards_total ?? 0;
  const names = Object.fromEntries((memory?.collections ?? []).map(item => [item.collection, item.name]));
  const staleCards = Object.entries(status?.cards_stale_by_collection ?? {});
  const [confirmBefore, confirmAfter] = t('admin.retrieval.maintenance.reindex.confirmBody').split('{boldAll}');

  return <SectionCard title={t('admin.retrieval.flow.title')} description={t('admin.retrieval.flow.description')}>
    <ErrorNotice message={statusError ?? actionError} />
    {!status && !statusError && <LoadingState label={t('admin.retrieval.flow.loading')} />}
    {status && <ol className="space-y-5">
      <li className="flex gap-3">
        <StepBadge index={1} state="done" />
        <div><h3 className="font-semibold text-slate-950">{t('admin.retrieval.flow.step1.title')}</h3>
          <p className="mt-1 text-sm text-slate-500">{status.model ? t('admin.retrieval.flow.step1.current', { model: status.model }) : t('admin.retrieval.flow.step1.hint')}</p></div>
      </li>
      <li className="flex gap-3">
        <StepBadge index={2} state={vectorsDone ? 'done' : 'active'} />
        <div className="min-w-0 flex-1 space-y-3"><h3 className="font-semibold text-slate-950">{t('admin.retrieval.flow.step2.title')}</h3>
          {!counted && <p className="text-sm text-slate-500">{t('admin.retrieval.flow.unsupported')}</p>}
          {counted && <>
            <Progress label={t('admin.retrieval.flow.step2.chunks')} current={status.chunks_current ?? 0} total={chunksTotal} />
            {cardsTotal > 0 && <Progress label={t('admin.retrieval.flow.step2.cards')} current={status.cards_current ?? 0} total={cardsTotal} />}
            <p role="status" className="text-sm text-slate-600">
              {active && <LoaderCircle aria-hidden className="mr-1 inline h-4 w-4 animate-spin" />}
              {t(`admin.retrieval.flow.phase.${phase}`, { processed: run?.processed ?? 0, total: run?.total ?? 0, failed: run?.failed ?? 0 })}
              {!active && stale > 0 && <> {t('admin.retrieval.flow.stale', { count: stale })}</>}
            </p>
            {active && !blocking && run?.model && <p className="text-sm text-amber-700">{t('admin.retrieval.flow.otherModel', { model: run.model })}</p>}
            {run?.error && <p className="text-sm text-red-600">{t('admin.retrieval.flow.runError', { error: run.error })}</p>}
            {providerChanged && <p className="text-sm text-amber-700">{t('admin.retrieval.flow.providerChanged')}</p>}
          </>}
          <div className="flex flex-wrap gap-2">
            {providerChanged && <Button onClick={startNow(false)} disabled={blocking || starting}>
              {starting ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}{t('admin.retrieval.flow.startFull')}
            </Button>}
            {counted && !providerChanged && (stale > 0 || failedRun) && <Button onClick={startNow(true)} disabled={blocking || starting}>
              {starting ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <RotateCcw className="h-4 w-4" />}
              {failedRun ? t('admin.retrieval.flow.retryFailed') : t('admin.retrieval.flow.startMissing')}
            </Button>}
            <Button variant="outline" onClick={() => setConfirmAll(true)} disabled={blocking || starting}>
              <RefreshCw className="h-4 w-4" />{t('admin.retrieval.flow.startAll')}
            </Button>
          </div>
          {notice && <p className="text-sm text-slate-600">{notice}</p>}
        </div>
      </li>
      <li className="flex gap-3">
        <StepBadge index={3} state={memoryDone ? 'done' : vectorsDone ? 'active' : 'waiting'} />
        <div className="space-y-1 text-sm text-slate-500"><h3 className="font-semibold text-slate-950">{t('admin.retrieval.flow.step3.title')}</h3>
          <p>{t('admin.retrieval.flow.step3.unaffected')}</p>
          {counted && staleCards.length > 0 && !active && <p>{t('admin.retrieval.flow.step3.staleCards', { list: staleCards.map(([slug, count]) => `${names[slug] ?? slug} (${count})`).join(', ') })}</p>}
          {memoryBusy > 0 && <p>{t('admin.retrieval.flow.step3.building', { count: memoryBusy })} <Link className="font-medium text-emerald-700 underline" href="/admin/ki?bereich=wissensgedaechtnis">{t('admin.retrieval.flow.step3.open')}</Link></p>}
          {memoryError && <p className="text-xs text-red-600">{t('admin.retrieval.flow.step3.unknown', { error: memoryError })}</p>}
        </div>
      </li>
      <li className="flex gap-3">
        <StepBadge index={4} state={memoryDone ? 'done' : 'waiting'} />
        <div><h3 className="font-semibold text-slate-950">{t('admin.retrieval.flow.step4.title')}</h3>
          <p className="mt-1 text-sm text-slate-500">{memoryDone ? t('admin.retrieval.flow.step4.done') : t('admin.retrieval.flow.step4.pending')}</p></div>
      </li>
    </ol>}
    {confirmAll && (
      <ConfirmDialog
        title={t('admin.retrieval.flow.startAll')}
        body={<p>{confirmBefore}<strong>{t('admin.retrieval.maintenance.all')}</strong>{confirmAfter}</p>}
        confirmLabel={t('admin.retrieval.maintenance.reindex.confirmLabel')}
        onClose={() => setConfirmAll(false)}
        onConfirm={async () => { await start(false); setConfirmAll(false); }}
      />
    )}
  </SectionCard>;
}

// --- Index-Wartung --------------------------------------------------------
//
// The release rebuild: a rarely-used admin action, far more expensive than a
// normal config save (a full re-delivery of every release), gated by its own
// ConfirmDialog so the cost explanation has room to be specific. The vector
// re-embedding moved to the guided embedding change above (Suche und Modelle).

const REBUILD_STATUS_PATH = '/api/v1/admin/knowledge/rebuild-status';
// Worker-driven release delivery has no "done" signal -- polling just runs
// for a bounded window after the action starts, long enough to see the
// numbers move, then stops on its own so the button doesn't stay disabled forever.
const STATUS_POLL_WINDOW_MS = 120_000;

type RebuildStatus = {
  total_releases: number; withdrawn: number; pending: number; sent: number; failed: number; last_sent_at: string | null;
};

export function IndexMaintenanceSection() {
  const { t } = useI18n();
  const [confirming, setConfirming] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeError, setNoticeError] = useState<string | null>(null);

  const [rebuildBusy, setRebuildBusy] = useState(false);
  const [rebuildStatus, setRebuildStatus] = useState<RebuildStatus | null>(null);
  const [rebuildStatusError, setRebuildStatusError] = useState<string | null>(null);

  useVisiblePolling(() => {
    apiJson<RebuildStatus>(REBUILD_STATUS_PATH).then(setRebuildStatus).catch(err => setRebuildStatusError(errorMessage(err)));
  }, rebuildBusy ? STATUS_POLL_MS : null);

  useEffect(() => {
    if (!rebuildBusy) return;
    const timer = setTimeout(() => setRebuildBusy(false), STATUS_POLL_WINDOW_MS);
    return () => clearTimeout(timer);
  }, [rebuildBusy]);

  const startRebuild = async () => {
    setNotice(null); setNoticeError(null);
    try {
      const result = await apiJson<{ requeued: number; worker_required: boolean }>('/api/v1/admin/knowledge/rebuild', { method: 'POST' });
      setNotice(t('admin.retrieval.maintenance.rebuild.started', { count: result.requeued }));
      setRebuildBusy(true);
      setRebuildStatusError(null);
    } catch (err) {
      setNoticeError(errorMessage(err));
      throw err;
    }
  };

  const [rebuildConfirmBefore, rebuildConfirmAfter] = t('admin.retrieval.maintenance.rebuild.confirmBody').split('{boldAll}');
  const boldAll = t('admin.retrieval.maintenance.all');

  return <SectionCard title={t('admin.retrieval.maintenance.title')} description={t('admin.retrieval.maintenance.description')}>
    <ErrorNotice message={noticeError} />
    <div className="grid gap-4 lg:grid-cols-2">
      <div className="rounded-xl border border-slate-200 p-4">
        <h3 className="font-semibold text-slate-950">{t('admin.retrieval.maintenance.reindex.title')}</h3>
        <p className="mt-1 text-sm text-slate-500">{t('admin.retrieval.maintenance.reindex.moved')}</p>
        <Link className="mt-3 inline-flex text-sm font-medium text-emerald-700 underline" href="/admin/ki?bereich=suche-modelle">{t('admin.retrieval.maintenance.reindex.open')}</Link>
      </div>
      <div className="rounded-xl border border-slate-200 p-4">
        <h3 className="font-semibold text-slate-950">{t('admin.retrieval.maintenance.rebuild.title')}</h3>
        <p className="mt-1 text-sm text-slate-500">{t('admin.retrieval.maintenance.rebuild.description')}</p>
        <Button className="mt-3" variant="outline" onClick={() => setConfirming(true)} disabled={rebuildBusy}>
          {rebuildBusy ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <Database className="h-4 w-4" />}
          {rebuildBusy ? t('admin.retrieval.maintenance.running') : t('admin.retrieval.maintenance.rebuild.title')}
        </Button>
        {rebuildStatusError && <p className="mt-2 text-xs text-red-600">{rebuildStatusError}</p>}
        {rebuildStatus && (
          <p className="mt-2 text-xs text-slate-500">
            {t('admin.retrieval.maintenance.rebuild.status', { count: rebuildStatus.total_releases, pending: rebuildStatus.pending, sent: rebuildStatus.sent, failed: rebuildStatus.failed, withdrawn: rebuildStatus.withdrawn })}
          </p>
        )}
      </div>
    </div>
    {notice && <p role="status" className="mt-4 text-sm text-slate-600">{notice}</p>}

    {confirming && (
      <ConfirmDialog
        title={t('admin.retrieval.maintenance.rebuild.title')}
        body={<p>{rebuildConfirmBefore}<strong>{boldAll}</strong>{rebuildConfirmAfter}</p>}
        confirmLabel={t('admin.retrieval.maintenance.rebuild.confirmLabel')}
        onClose={() => setConfirming(false)}
        onConfirm={async () => { await startRebuild(); setConfirming(false); }}
      />
    )}
  </SectionCard>;
}
