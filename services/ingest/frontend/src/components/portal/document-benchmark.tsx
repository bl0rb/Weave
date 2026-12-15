'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { CheckCheck, Columns3, X } from 'lucide-react';
import { ApiError, apiJson } from '@/lib/api';
import { portalError, type DocumentPreview } from '@/lib/portal';
import { adoptBenchmark, cancelBenchmarkVariant, isTerminalVariant, loadBenchmark, startBenchmark, variantLabel, type BenchmarkRun, type BenchmarkSection, type BenchmarkVariant } from '@/lib/portal-benchmark';
import { Button, buttonVariants } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/admin/admin-shared';
import { BackLink } from '@/components/back-link';
import { useI18n } from '@/i18n/provider';
import type { MessageKey } from '@/i18n/messages';
import { BenchmarkForm } from './benchmark-form';
import { EmptyState, Notice, PortalPage } from './shared';
import { backendText } from '@/i18n/backend';

type T = (key: MessageKey, vars?: Record<string, string | number>) => string;

/** How often a running comparison is reloaded. */
export const BENCHMARK_POLL_MS = 3000;

const STATUS_TONE: Record<string, string> = { FINISHED: 'success', FAILED: 'error', RUNNING: 'working', PENDING: 'neutral' };
const STATUS_LABEL: Record<string, MessageKey> = {
  FINISHED: 'portal.benchmark.status.finished',
  FAILED: 'portal.benchmark.status.failed',
  RUNNING: 'portal.benchmark.status.running',
  PENDING: 'portal.benchmark.status.pending',
};

export const benchmarkHref = (documentId: string) => `/reviews/${encodeURIComponent(documentId)}/benchmark`;

/**
 * 'Profile vergleichen' (/reviews/[id]/benchmark): starts a comparison of three
 * profiles on this document, polls it until every variant is terminal, shows the
 * results section by section in three columns and adopts the chosen one
 * (app/api/portal_benchmark.py). Offered where 'Erneut verarbeiten' is
 * (`can_benchmark`).
 */
export function DocumentBenchmark({ id }: { id: string }) {
  const { t, locale } = useI18n();
  const router = useRouter();
  const [preview, setPreview] = useState<DocumentPreview | null>(null);
  // undefined = not loaded yet; null = the document has no comparison.
  const [run, setRun] = useState<BenchmarkRun | null | undefined>(undefined);
  const [error, setError] = useState('');
  const [starting, setStarting] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [adopting, setAdopting] = useState<BenchmarkVariant | null>(null);
  const [cancelling, setCancelling] = useState<ReadonlySet<string>>(new Set());
  const localeRef = useRef(locale);
  useEffect(() => { localeRef.current = locale; }, [locale]);
  // Bumped when the result of a change the user made (start, cancel) is
  // shown: a poll response for a request sent before that is older than
  // what is on screen and is dropped, so it cannot undo a cancel or show a
  // cancelled variant as running again.
  const runVersion = useRef(0);

  const load = useCallback(() => Promise.all([
    apiJson<DocumentPreview>(`/api/v1/portal/documents/${encodeURIComponent(id)}`),
    loadBenchmark(id),
  ]).then(([document, comparison]) => { setPreview(document); setRun(comparison); setError(''); })
    .catch(err => setError(portalError(err, localeRef.current))), [id]);
  useEffect(() => { void load(); }, [load]);

  const running = Boolean(run && !run.adopted_at && run.variants.some(variant => !isTerminalVariant(variant)));
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      const version = runVersion.current;
      loadBenchmark(id).then(next => { if (runVersion.current === version) setRun(next); })
        .catch(err => setError(portalError(err, localeRef.current)));
    }, BENCHMARK_POLL_MS);
    return () => window.clearInterval(timer);
  }, [id, running]);

  async function start(profileIds: string[]) {
    if (!preview || starting) return;
    setStarting(true); setError('');
    try {
      const started = await startBenchmark(id, profileIds, preview.markdown_sha256);
      runVersion.current += 1;
      setRun(started);
      setFormOpen(false);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409 ? t('portal.benchmark.startConflict') : portalError(err, locale));
    } finally { setStarting(false); }
  }

  async function cancel(variant: BenchmarkVariant) {
    if (cancelling.has(variant.job_id)) return;
    setCancelling(current => new Set(current).add(variant.job_id));
    try {
      const updated = await cancelBenchmarkVariant(id, variant.job_id);
      runVersion.current += 1;
      setRun(updated);
      setError('');
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // It finished (or the comparison was adopted) just before the click.
        setError(t('portal.benchmark.cancelConflict'));
        void loadBenchmark(id).then(setRun).catch(() => {});
      } else {
        setError(portalError(err, locale));
      }
    } finally {
      setCancelling(current => { const next = new Set(current); next.delete(variant.job_id); return next; });
    }
  }

  async function adopt(variant: BenchmarkVariant) {
    if (!preview) return;
    try {
      await adoptBenchmark(id, variant.job_id, preview.markdown_sha256);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) throw new Error(t('portal.benchmark.adoptConflict'));
      throw new Error(portalError(err, locale));
    }
    router.push(`/reviews/${encodeURIComponent(id)}`);
  }

  const open = run && !run.adopted_at ? run : null;
  const showForm = Boolean(preview?.can_benchmark) && (!open || formOpen);
  return <PortalPage title={t('portal.benchmark.title')} eyebrow={preview?.original_filename ?? null} description={t('portal.benchmark.description')}
    actions={open && preview?.can_benchmark && !formOpen ? <Button variant="outline" onClick={() => setFormOpen(true)}>{t('portal.benchmark.restart')}</Button> : undefined}>
    <div className="portal-review-nav"><BackLink fallbackHref={`/reviews/${encodeURIComponent(id)}`} fallbackLabel={t('portal.benchmark.backLink')} className="portal-back" /></div>
    {error && <Notice error action={load}>{error}</Notice>}
    {run === undefined && !error && <Notice>{t('portal.benchmark.loading')}</Notice>}
    {run?.adopted_at && <Notice>{t('portal.benchmark.adoptedNotice', { name: run.adopted_by ?? '—' })}</Notice>}
    {preview && run !== undefined && !preview.can_benchmark && !open && <EmptyState title={t('portal.benchmark.unavailableTitle')}>{t('portal.benchmark.unavailableBody')}</EmptyState>}
    {showForm && <section className="portal-panel portal-form-panel" aria-labelledby="benchmark-form-title">
      <h2 id="benchmark-form-title">{t('portal.benchmark.formHeading')}</h2>
      <BenchmarkForm busy={starting} onSubmit={start} onCancel={open ? () => setFormOpen(false) : undefined} />
    </section>}
    {open && <BenchmarkComparison run={open} canAdopt={Boolean(preview?.can_benchmark)} onAdopt={setAdopting} onCancel={cancel} cancelling={cancelling} t={t} />}
    {adopting && <ConfirmDialog title={t('portal.benchmark.adoptConfirmTitle')}
      body={<>
        <p>{t('portal.benchmark.adoptConfirmBody', { label: variantLabel(adopting, locale) })}</p>
        {open?.variants.some(variant => !isTerminalVariant(variant)) && <p className="portal-field-error">{t('portal.benchmark.adoptRunningWarning')}</p>}
      </>}
      confirmLabel={t('portal.benchmark.adopt')} onClose={() => setAdopting(null)} onConfirm={() => adopt(adopting)} />}
  </PortalPage>;
}

/** Lines of `cell` that are not in every other present cell of the row: the differences to highlight. */
function differingLines(section: BenchmarkSection, index: number): Set<number> {
  const others = section.cells.filter((cell, position) => position !== index && cell.present).map(cell => new Set(cell.lines));
  const lines = section.cells[index].lines;
  return new Set(lines.map((line, position) => (others.some(other => !other.has(line)) ? position : -1)).filter(position => position >= 0));
}

export function BenchmarkComparison({ run, canAdopt, onAdopt, onCancel, cancelling, t }: {
  run: BenchmarkRun; canAdopt: boolean; onAdopt: (variant: BenchmarkVariant) => void;
  onCancel?: (variant: BenchmarkVariant) => void; cancelling?: ReadonlySet<string>; t: T;
}) {
  const { locale, formatNumber } = useI18n();
  const [onlyDifferences, setOnlyDifferences] = useState(false);
  const sections = run.sections ?? [];
  const shown = onlyDifferences ? sections.filter(section => section.differs) : sections;
  const columns = { gridTemplateColumns: `repeat(${run.variants.length}, minmax(0, 1fr))` };
  return <>
    {run.stale && <Notice error>{t('portal.benchmark.staleNotice')}</Notice>}
    {run.variants.some(variant => !isTerminalVariant(variant))
      && <Notice>{t(run.sections === null ? 'portal.benchmark.runningNotice' : 'portal.benchmark.partialNotice')}</Notice>}
    <section className="portal-panel portal-benchmark" aria-label={t('portal.benchmark.resultsAria')}>
      <div className="portal-benchmark-row portal-benchmark-head" style={columns}>
        {run.variants.map(variant => <div key={variant.job_id} className="portal-benchmark-variant">
          <h2>{variantLabel(variant, locale)}</h2>
          <p className="portal-benchmark-meta">
            {variant.cancelled
              ? <span className="portal-badge portal-badge-neutral">{t('portal.benchmark.status.cancelled')}</span>
              : <span className={`portal-badge portal-badge-${STATUS_TONE[variant.status] ?? 'neutral'}`}>{STATUS_LABEL[variant.status] ? t(STATUS_LABEL[variant.status]) : variant.status}</span>}
            {variant.quality_grade && <span className="portal-badge portal-badge-neutral">{t('portal.documents.grade', { grade: variant.quality_grade })}</span>}
            {variant.used_fallback && <span className="portal-badge portal-badge-warning" title={t('portal.benchmark.fallbackHint')}>{t('portal.benchmark.fallback')}</span>}
          </p>
          {variant.duration_seconds != null && <p className="portal-field-hint">{t('portal.benchmark.duration', { seconds: formatNumber(Math.round(variant.duration_seconds * 10) / 10) })}</p>}
          {variant.status === 'FAILED' && !variant.cancelled && variant.error_message && <p className="portal-field-error">{backendText(variant.error_message)}</p>}
          {canAdopt && !run.stale && variant.status === 'FINISHED' && run.sections !== null
            && <Button size="sm" onClick={() => onAdopt(variant)}><CheckCheck size={15} aria-hidden="true" />{t('portal.benchmark.adopt')}</Button>}
          {canAdopt && onCancel && !isTerminalVariant(variant)
            && <Button size="sm" variant="outline" aria-label={t('portal.benchmark.cancelAria', { label: variantLabel(variant, locale) })}
              disabled={cancelling?.has(variant.job_id)} onClick={() => onCancel(variant)}><X size={15} aria-hidden="true" />{t('portal.benchmark.cancel')}</Button>}
        </div>)}
      </div>
      {run.sections !== null && <label className="portal-choice portal-benchmark-filter">
        <input type="checkbox" checked={onlyDifferences} onChange={event => setOnlyDifferences(event.target.checked)} />
        {t('portal.benchmark.onlyDifferences', { count: sections.filter(section => section.differs).length })}
      </label>}
      {run.sections !== null && !shown.length && <p className="portal-field-hint portal-benchmark-empty">{onlyDifferences ? t('portal.benchmark.noDifferences') : t('portal.benchmark.noSections')}</p>}
      {shown.map((section, index) => {
        const heading = section.heading_path.filter(Boolean).join(' › ') || t('portal.diff.noHeading');
        return <section key={`${section.heading_path.join('\u0000')}-${index}`} aria-label={heading}
          className={`portal-benchmark-section${section.differs ? ' portal-benchmark-differs' : ''}`}>
          <header><h3>{heading}</h3>{section.differs && <span className="portal-badge portal-badge-warning">{t('portal.benchmark.differs')}</span>}</header>
          <div className="portal-benchmark-row" style={columns}>
            {section.cells.map((cell, position) => {
              const variant = run.variants[position];
              if (variant && !isTerminalVariant(variant)) return <div key={position} className="portal-benchmark-cell portal-benchmark-missing">{t('portal.benchmark.stillProcessing')}</div>;
              if (variant?.status !== 'FINISHED') return <div key={position} className="portal-benchmark-cell portal-benchmark-missing">{t('portal.benchmark.noResult')}</div>;
              if (!cell.present) return <div key={position} className="portal-benchmark-cell portal-benchmark-missing">{t('portal.benchmark.sectionMissing')}</div>;
              const marked = section.differs ? differingLines(section, position) : new Set<number>();
              return <div key={position} className="portal-benchmark-cell">
                {cell.lines.map((line, lineIndex) => marked.has(lineIndex)
                  ? <mark key={lineIndex} className="portal-benchmark-line portal-benchmark-line-differs">{line}</mark>
                  : <span key={lineIndex} className="portal-benchmark-line">{line}</span>)}
              </div>;
            })}
          </div>
        </section>;
      })}
    </section>
  </>;
}

export function BenchmarkTrigger({ id, className }: { id: string; className?: string }) {
  const { t } = useI18n();
  return <Link href={benchmarkHref(id)} className={buttonVariants({ variant: 'outline', className })}><Columns3 size={16} aria-hidden="true" />{t('portal.reviews.benchmarkTrigger')}</Link>;
}
