'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { ChevronDown, ChevronRight, LoaderCircle, RotateCcw } from 'lucide-react';
import { useParams } from 'next/navigation';

import { Button, buttonVariants } from '@/components/ui/button';
import { BackLink } from '@/components/back-link';
import { PortalPage } from '@/components/portal/shared';
import { ImportSyncButton, MissingConfluencePages } from '@/components/portal/import-sync';
import { WeaveIngestLogo } from '@/components/weave-ingest-logo';
import { ApiError, apiJson } from '@/lib/api';
import { formatBytes } from '@/components/dashboard/shared';
import {
  type ImportRunCancelResponse,
  type ImportRunDetail,
  canEditRun,
  importJobStatusChip,
  isRunActive,
  runScopeLabel,
  runStatusChip,
  runTitle,
} from '@/lib/imports';
import { useI18n } from '@/i18n/provider';
import { useAuth } from '@/lib/auth-context';
import { backendText } from '@/i18n/backend';
import { activeLocale, INTL_LOCALE } from '@/i18n/config';

const POLL_INTERVAL_MS = 2500;
const MAX_POLL_BACKOFF_MS = 30_000;

type JobDetailForFolder = {
  processing_info?: {
    settings?: {
      folder?: string | null;
      subfolder?: string | null;
    } | null;
  } | null;
};

export default function ImportRunPage() {
  const { t, locale } = useI18n();
  const { user } = useAuth();
  const params = useParams<{ id: string }>();
  const runId = params.id;

  const [run, setRun] = useState<ImportRunDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [errorsOpen, setErrorsOpen] = useState(false);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [cancelMessage, setCancelMessage] = useState<string | null>(null);
  const [jobsHref, setJobsHref] = useState('/jobs');
  const withdrawalPending = run?.missing_pages?.some(page => page.withdrawal_status === 'pending') ?? false;

  // Poll the run detail every 2.5 s while pending/running; the timeout chain
  // ends on terminal status and is cleared on unmount. Consecutive failures
  // back off (doubling, capped at 30 s), and polling pauses while the tab is
  // hidden and resumes when it becomes visible again.
  useEffect(() => {
    if (!runId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let failures = 0;
    let pausedWhileHidden = false;

    const tick = async () => {
      timer = null;
      if (document.visibilityState !== 'visible') {
        pausedWhileHidden = true;
        return;
      }
      try {
        const detail = await apiJson<ImportRunDetail>(`/api/v1/import/runs/${runId}`, { cache: 'no-store' });
        if (cancelled) return;
        setRun(detail);
        setLoadError(null);
        failures = 0;
        if (isRunActive(detail.status) || detail.missing_pages?.some(page => page.withdrawal_status === 'pending')) {
          timer = setTimeout(() => void tick(), POLL_INTERVAL_MS);
        }
      } catch (error) {
        if (cancelled) return;
        if (error instanceof ApiError && error.status === 404) {
          setNotFound(true);
          return;
        }
        setLoadError(error instanceof ApiError ? error.detail : t('portal.importDetail.loadFailed'));
        // Transient failure: keep polling (with backoff) so a recovering
        // backend resumes updates.
        failures += 1;
        timer = setTimeout(() => void tick(), Math.min(POLL_INTERVAL_MS * 2 ** failures, MAX_POLL_BACKOFF_MS));
      }
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible' && pausedWhileHidden && !cancelled) {
        pausedWhileHidden = false;
        void tick();
      }
    };

    document.addEventListener('visibilitychange', onVisibilityChange);
    void tick();
    return () => {
      cancelled = true;
      document.removeEventListener('visibilitychange', onVisibilityChange);
      if (timer !== null) clearTimeout(timer);
    };
  }, [runId, withdrawalPending, t]);

  // "View in Jobs" filtered to the run's folder: the run payload does not
  // carry its options, so read folder/subfolder off the first created job.
  useEffect(() => {
    if (!run || isRunActive(run.status) || run.jobs.length === 0) return;
    let cancelled = false;
    const resolveFolder = async () => {
      try {
        const job = await apiJson<JobDetailForFolder>(`/api/v1/jobs/${run.jobs[0].id}`, { cache: 'no-store' });
        if (cancelled) return;
        const settings = job.processing_info?.settings;
        const folder = (settings?.folder ?? '').trim();
        const subfolder = (settings?.subfolder ?? '').trim();
        const path = [folder, subfolder].filter(Boolean).join('/');
        if (path) setJobsHref(`/jobs?folder=${encodeURIComponent(path)}`);
      } catch {
        // Fall back to the unfiltered jobs page.
      }
    };
    void resolveFolder();
    return () => {
      cancelled = true;
    };
  }, [run]);

  const cancelRun = async () => {
    if (!run) return;
    if (!window.confirm(t('portal.importDetail.cancelConfirm'))) return;
    setCancelBusy(true);
    setCancelMessage(null);
    try {
      const result = await apiJson<ImportRunCancelResponse>(`/api/v1/import/runs/${run.id}/cancel`, {
        method: 'POST',
      });
      setRun((current) =>
        current ? { ...current, status: result.status, cancel_requested: result.cancel_requested } : current,
      );
      if (result.status === 'running' && result.cancel_requested) {
        setCancelMessage(t('portal.importDetail.cancelRequested'));
      }
    } catch (error) {
      setCancelMessage(error instanceof ApiError ? error.detail : t('portal.importDetail.cancelFailed'));
    } finally {
      setCancelBusy(false);
    }
  };

  if (notFound) {
    return (
      <PortalPage title={t('portal.importDetail.notFoundTitle')} description={t('portal.importDetail.notFoundBody')}>
        <BackLink fallbackHref="/imports" fallbackLabel={t('portal.importDetail.backToImports')} />
      </PortalPage>
    );
  }

  if (!run) {
    return (
      <main id="main-content" className="portal-page">
        <div className="flex items-center gap-2 py-6 text-[15px] text-slate-600">
          <LoaderCircle className="h-4 w-4 animate-spin" /> {t('portal.importDetail.loading')}
        </div>
        {loadError && <p className="text-[15px] text-red-600">{loadError}</p>}
      </main>
    );
  }

  const active = isRunActive(run.status);
  // The API caps discovery at the run's max_pages, so pages_discovered is
  // already min(discovered, max_pages); it is the poll-time denominator.
  const denominator = Math.max(run.pages_discovered, 1);
  const progressPct = Math.min(100, Math.round((run.pages_imported / denominator) * 100));
  const totalBytes = run.artifact_bytes + run.content_bytes;

  return (
    <PortalPage
      eyebrow={t('portal.importDetail.eyebrow')}
      title={runTitle(run, locale)}
      description={`${run.scope_type === 'space' ? t('portal.importDetail.scopeSpaceLabel', { value: run.scope_value }) : run.scope_type === 'url' ? t('portal.imports.scopeUrl', { value: run.scope_value }) : run.scope_type === 'api' ? runScopeLabel(run, locale) : t('portal.importDetail.scopePageLabel', { value: run.scope_value })}${run.owner ? ` · ${t('portal.importDetail.startedBy', { name: run.owner.username })}` : ''} · ${new Date(run.created_at).toLocaleString(INTL_LOCALE[activeLocale()])}`}
      actions={<>
        {run.can_sync && <ImportSyncButton runId={run.id} />}
        <span className={`rounded px-2 py-1 text-[13px] ${runStatusChip[run.status]}`}>{run.status}</span>
        {canEditRun(run, user?.id) && (
          <Link href={`/imports/new?from=${run.id}`} className={buttonVariants({ variant: 'outline' })}>
            <RotateCcw className="mr-2 h-4 w-4" /> {t('portal.importDetail.editRerun')}
          </Link>
        )}
        {active && (
          <Button variant="outline" onClick={() => void cancelRun()} disabled={cancelBusy || run.cancel_requested}>
            {cancelBusy ? t('portal.importDetail.cancelling') : run.cancel_requested ? t('portal.importDetail.cancellingLabel') : t('portal.importDetail.cancel')}
          </Button>
        )}
      </>}
    >
      <BackLink fallbackHref="/imports" fallbackLabel={t('portal.importDetail.backToImports')} />
        {loadError && <p className="mb-4 text-sm text-amber-700">{loadError} {t('portal.importDetail.retrying')}</p>}
        {cancelMessage && <p className="mb-4 text-sm text-slate-600">{cancelMessage}</p>}
        <MissingConfluencePages runId={run.id} pages={run.missing_pages ?? []} canRemove={run.can_remove_missing ?? false} onChanged={async () => setRun(await apiJson<ImportRunDetail>(`/api/v1/import/runs/${run.id}`, { cache: 'no-store' }))} />
        {run.error_message && (
          <p className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {backendText(run.error_message)}
          </p>
        )}

        <section className="mb-6 rounded-xl border border-slate-200 bg-white p-5 shadow-[0_20px_60px_rgba(15,23,42,0.05)]">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <p className="flex items-center gap-3 text-sm font-semibold text-slate-950">
              {active && <WeaveIngestLogo animation="loop" className="h-8 w-8 flex-none" />}
              {t('portal.importDetail.pagesImportedSummary', { imported: run.pages_imported, discovered: run.pages_discovered })}
            </p>
            <p className="text-xs font-semibold text-slate-600">{progressPct}%</p>
          </div>
          <div
            className="mt-3 h-2 overflow-hidden rounded-full bg-slate-100"
            role="progressbar"
            aria-label={t('portal.importDetail.progressAria')}
            aria-valuemin={0}
            aria-valuemax={run.pages_discovered}
            aria-valuenow={run.pages_imported}
          >
            <div className="h-full rounded-full bg-emerald-500 transition-all" style={{ width: `${progressPct}%` }} />
          </div>
          {active && run.current_page_title && (
            <p className="mt-2 flex items-center gap-2 text-xs text-slate-500">
              <LoaderCircle className="h-3.5 w-3.5 animate-spin" /> {t('portal.importDetail.currentPageLabel', { title: run.current_page_title })}
            </p>
          )}
          <div className="mt-4 grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
            <div className="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2">
              <p className="text-xs text-slate-500">{t('portal.importDetail.statPages')}</p>
              <p className="font-semibold text-slate-950">
                {run.pages_imported} / {run.pages_discovered}
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2">
              <p className="text-xs text-slate-500">{t('portal.importDetail.statFailedPages')}</p>
              <p className={`font-semibold ${run.pages_failed > 0 ? 'text-red-600' : 'text-slate-950'}`}>
                {run.pages_failed}
              </p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2">
              <p className="text-xs text-slate-500">{t('portal.importDetail.statAttachments')}</p>
              <p className="font-semibold text-slate-950">{run.attachments_saved}</p>
            </div>
            <div className="rounded-xl border border-slate-200 bg-slate-50 px-3 py-2">
              <p className="text-xs text-slate-500">{t('portal.importDetail.statStoredBytes')}</p>
              <p className="font-semibold text-slate-950">{formatBytes(totalBytes)}</p>
            </div>
          </div>
          {run.status === 'finished' && (
            <div className="mt-4">
              <Link href={jobsHref} className={buttonVariants()}>{t('portal.importDetail.viewInJobs')}</Link>
            </div>
          )}
        </section>

        {run.errors.length > 0 && (
          <section className="mb-6 rounded-xl border border-slate-200 bg-white p-5 shadow-[0_20px_60px_rgba(15,23,42,0.05)]">
            <button
              type="button"
              onClick={() => setErrorsOpen((value) => !value)}
              aria-expanded={errorsOpen}
              className="flex w-full items-center justify-between text-left"
            >
              <span className="flex items-center gap-2 text-sm font-semibold text-slate-950">
                {errorsOpen ? (
                  <ChevronDown className="h-4 w-4 text-slate-500" />
                ) : (
                  <ChevronRight className="h-4 w-4 text-slate-500" />
                )}
                {t('portal.importDetail.pageErrorsHeading')}
              </span>
              <span className="text-xs text-slate-500">{t('portal.importDetail.entryCount', { count: run.errors.length })}</span>
            </button>
            {errorsOpen && (
              <ul className="mt-3 space-y-2.5">
                {run.errors.map((entry, index) => (
                  <li
                    key={`${entry.page_id}-${index}`}
                    className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900"
                  >
                    <p className="font-semibold">{entry.title || (entry.page_id ? t('portal.importDetail.pageNumberFallback', { id: entry.page_id }) : t('portal.importDetail.runNoteFallback'))}</p>
                    <p className="mt-0.5">{backendText(entry.error)}</p>
                  </li>
                ))}
              </ul>
            )}
          </section>
        )}

        <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-[0_20px_60px_rgba(15,23,42,0.05)]">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-4">
            <h2 className="text-[17px] font-semibold">{t('portal.importDetail.importedJobsHeading')}</h2>
            <p className="text-sm text-slate-500">{t('portal.importDetail.jobsCount', { count: run.jobs.length })}</p>
          </div>
          {run.jobs.length === 0 ? (
            <p className="py-4 text-sm text-slate-600">
              {active ? t('portal.importDetail.jobsWillAppear') : t('portal.importDetail.noJobsCreated')}
            </p>
          ) : (
            <ul className="divide-y divide-slate-100">
              {run.jobs.map((job) => (
                <li key={job.id} className="flex items-center justify-between gap-3 py-2.5">
                  <Link
                    href={`/jobs/${job.id}`}
                    className="min-w-0 flex-1 truncate text-sm font-medium text-slate-950 hover:text-emerald-700"
                  >
                    {job.title}
                  </Link>
                  <span className={`shrink-0 rounded px-2 py-1 text-xs ${importJobStatusChip[job.status]}`}>
                    {job.status}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>

    </PortalPage>
  );
}
