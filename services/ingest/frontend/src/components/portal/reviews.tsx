'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { Ban, CheckCheck, Download, PauseCircle, Pencil, RefreshCw, ShieldCheck, Trash2, TriangleAlert } from 'lucide-react';
import { ApiError, apiJson } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { Button, buttonVariants } from '@/components/ui/button';
import { ConfirmDialog, apiSend } from '@/components/admin/admin-shared';
import { MarkdownView, type JobArtifact } from '@/components/markdown/markdown-view';
import { dateLabel, documentState, downloadPortalFile, jsonBody, loadDocuments, markdownDownloadName, parkPortalDocument, portalError, reindexPortalDocument, skipPortalDocument, unskipPortalDocument, type DocumentPage, type DocumentPreview, type PortalConfig, type PortalDocument, type QualityGradeFilter, type Publication, type ReviewStateFilter } from '@/lib/portal';
import { BulkActionBar, DocumentTable, EmptyState, Notice, Pagination, PortalPage, QualityGradeFilterRow, QualityGradeLegend, originLabel, useBulkSelection } from './shared';
import { ReprocessForm } from './reprocess-form';
import { BenchmarkTrigger } from './document-benchmark';
import { MarkdownEditor } from './markdown-editor';
import { IndexingProgress } from './indexing-progress';
import { BackLink } from '@/components/back-link';
import { TechnicalDetailsButton } from './technical-details';
import { FindingsList, HighlightedMarkdown } from './quality-highlights';
import { DocumentAnalysisPanel } from './document-analysis';
import { DocumentReviewPanel } from './document-review-panel';
import { useIndexingStatus } from '@/lib/use-indexing-status';
import { currentReleaseStatus } from '@/lib/indexing-status';
import { useI18n } from '@/i18n/provider';
import { backendText } from '@/i18n/backend';
import { translate, type MessageKey } from '@/i18n/messages';
import type { Locale } from '@/i18n/config';

/** How many open review documents the detail page's previous/next navigation pages through. */
const REVIEW_QUEUE_LIMIT = 200;
/** The queue is reused this long, so stepping through documents with "Nächstes" doesn't refetch it on every page. */
const REVIEW_QUEUE_TTL_MS = 60_000;
type ReviewQueue = { ids: string[]; total: number; fetchedAt: number };
let reviewQueueCache: ReviewQueue | null = null;
/** For tests only: forget the cached review queue. */
export function resetReviewQueueCache() { reviewQueueCache = null; }
function loadReviewQueue(): Promise<ReviewQueue> {
  if (reviewQueueCache && Date.now() - reviewQueueCache.fetchedAt < REVIEW_QUEUE_TTL_MS) return Promise.resolve(reviewQueueCache);
  return loadDocuments(undefined, 0, 'review', undefined, REVIEW_QUEUE_LIMIT).then(page => {
    const ids = (page.items ?? []).map(document => document.id);
    return reviewQueueCache = { ids, total: page.total ?? ids.length, fetchedAt: Date.now() };
  });
}

const qualityMissingReasonKeys: Record<string, MessageKey> = {
  not_finished: 'portal.reviews.quality.reason.notFinished',
  failed: 'portal.reviews.quality.reason.failed',
  legacy: 'portal.reviews.quality.reason.legacy',
  import_without_gate: 'portal.reviews.quality.reason.importWithoutGate',
  unknown: 'portal.reviews.quality.reason.unknown',
};
function qualityMissingReasonText(reason: string | null, locale: Locale): string {
  const key = (reason && qualityMissingReasonKeys[reason]) || qualityMissingReasonKeys.unknown;
  return translate(locale, key);
}

function reviewStateChips(t: (key: MessageKey) => string): Array<{ value: ReviewStateFilter; label: string }> {
  return [
    { value: 'review', label: t('portal.reviews.stateReview') },
    { value: 'all', label: t('portal.reviews.stateAll') },
    { value: 'parked', label: t('portal.documents.state.parked') },
    { value: 'skipped', label: t('portal.documents.state.skipped') },
  ];
}

/** Queued or running documents cannot be released, parked or skipped yet. */
function isSettled(document: PortalDocument): boolean {
  return document.status !== 'PENDING' && document.status !== 'RUNNING';
}

export function ReviewInbox() {
  const { t, locale } = useI18n();
  const [documents, setDocuments] = useState<DocumentPage | null>(null);
  const [offset, setOffset] = useState(0);
  const [reviewState, setReviewState] = useState<ReviewStateFilter>('review');
  const [qualityGrade, setQualityGrade] = useState<QualityGradeFilter>('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const requestSeq = useRef(0);
  const load = useCallback(() => {
    const seq = ++requestSeq.current;
    return loadDocuments(undefined, offset, reviewState, qualityGrade || undefined)
      .then(docs => { if (seq === requestSeq.current) { setDocuments(docs); setError(''); } })
      .catch(err => { if (seq === requestSeq.current) setError(portalError(err, locale)); });
  }, [offset, reviewState, qualityGrade, locale]);
  useEffect(() => { void load(); }, [load]);
  const bulk = useBulkSelection({ documents: documents?.items ?? [], acrossPages: true, onNotice: setNotice, onError: setError, onDone: () => { setDocuments(null); return load(); } });
  return <PortalPage title={t('portal.reviews.title')} description={t('portal.reviews.description')} actions={<Button variant="outline" onClick={load}>{t('common.refresh')}</Button>}>
    <div className="portal-filter-row" role="group" aria-label={t('portal.reviews.selectionAria')}>{reviewStateChips(t).map(chip => <button key={chip.value} aria-pressed={chip.value === reviewState} onClick={() => { setReviewState(chip.value); setOffset(0); setDocuments(null); bulk.clear(); }}>{chip.label}</button>)}</div>
    <QualityGradeFilterRow value={qualityGrade} onChange={value => { setQualityGrade(value); setOffset(0); setDocuments(null); }} />
    <QualityGradeLegend />
    {error && <Notice error action={load}>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    <BulkActionBar {...bulk.barProps} />
    <section className="portal-panel">{!documents && !error ? <p role="status" className="portal-loading">{t('portal.tasks.documentsLoading')}</p> : documents?.items.length ? <><DocumentTable documents={documents.items} selectedIds={bulk.selectedIds} onToggle={bulk.toggle} canSelect={isSettled} onToggleAll={checked => bulk.selectAll(documents.items.filter(isSettled).map(document => document.id), checked)} /><Pagination offset={offset} total={documents.total} onChange={value => { setDocuments(null); setOffset(value); }} /></> : !error && <EmptyState title={reviewState === 'review' ? t('portal.reviews.emptyReviewTitle') : reviewState === 'skipped' ? t('portal.reviews.emptySkippedTitle') : reviewState === 'parked' ? t('portal.reviews.emptyParkedTitle') : t('portal.reviews.emptyUnassignedTitle')} href="/sources/new" action={t('portal.chrome.addSource')}>{reviewState === 'review' ? t('portal.reviews.emptyReviewBody') : t('portal.reviews.emptyOtherBody')}</EmptyState>}</section>
    {bulk.bulkDeleting && <ConfirmDialog title={t('portal.spaces.deleteDocumentsTitle')} body={<p>{t('portal.spaces.deleteDocumentsBody', { count: bulk.count })}</p>} confirmLabel={t('portal.spaces.deleteDocumentsTitle')} onClose={bulk.closeDelete} onConfirm={() => bulk.runBulk('delete')} />}
  </PortalPage>;
}

/** "Hochgeladen von … am …" and "Bearbeitet von … am …" for the origin row. */
function provenance(preview: DocumentPreview, t: (key: MessageKey, vars?: Record<string, string | number>) => string, locale: Locale): string[] {
  const source = preview.source;
  if (!source) return [];
  const lines: string[] = [];
  const date = source.uploaded_at ? dateLabel(source.uploaded_at, locale) : null;
  const name = source.uploaded_by;
  if (source.kind === 'mail') {
    if (date) lines.push(t('portal.reviews.receivedOn', { date }));
  } else if (source.kind === 'confluence' || source.kind === 'website' || source.kind === 'api') {
    if (name && date) lines.push(t('portal.reviews.importedByOn', { name, date }));
    else if (date) lines.push(t('portal.reviews.importedOn', { date }));
  } else if (name && date) {
    lines.push(t('portal.reviews.uploadedByOn', { name, date }));
  } else if (date) {
    lines.push(t('portal.reviews.uploadedOn', { date }));
  }
  if (source.edited_by && source.edited_at) lines.push(t('portal.reviews.editedByOn', { name: source.edited_by, date: dateLabel(source.edited_at, locale) }));
  return lines;
}

export function ReviewDocument({ id, initialEdit = false }: { id: string; initialEdit?: boolean }) {
  return <ReviewDocumentContent key={id} id={id} initialEdit={initialEdit} />;
}

function ReviewDocumentContent({ id, initialEdit }: { id: string; initialEdit: boolean }) {
  const router = useRouter();
  const { user } = useAuth();
  const { t, locale, formatNumber } = useI18n();
  const [preview, setPreview] = useState<DocumentPreview | null>(null);
  const [config, setConfig] = useState<PortalConfig | null>(null);
  const [error, setError] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [reprocessOpen, setReprocessOpen] = useState(false);
  const [reprocessStarted, setReprocessStarted] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [downloadingDiagnostics, setDownloadingDiagnostics] = useState(false);
  const [deciding, setDeciding] = useState<'skip' | 'park' | 'unskip' | null>(null);
  const [confirmReindex, setConfirmReindex] = useState(false);
  const [editing, setEditing] = useState(false);
  const [loads, setLoads] = useState(0);
  const [highlight, setHighlight] = useState(false);
  const [jumpTick, setJumpTick] = useState(0);
  const jumpTo = useRef<string | null>(null);
  const editOpened = useRef(false);
  const [artifacts, setArtifacts] = useState<JobArtifact[] | null>(null);
  const [queue, setQueue] = useState<{ ids: string[]; total: number } | null>(null);
  const startedHeading = useRef<HTMLHeadingElement>(null);
  // Latest locale for error text without making it a `load` dependency: a
  // language switch must not reload and reset the confirmation/reprocess form.
  const localeRef = useRef(locale);
  useEffect(() => { localeRef.current = locale; }, [locale]);
  const editingRef = useRef(editing);
  useEffect(() => { editingRef.current = editing; }, [editing]);
  const load = useCallback(() => Promise.all([apiJson<DocumentPreview>(`/api/v1/portal/documents/${encodeURIComponent(id)}`), apiJson<PortalConfig>('/api/v1/portal/config')])
    .then(([content, configuration]) => { setPreview(content); setConfig(configuration); setLoads(count => count + 1);
      // `?edit=1` (from the old job page): open the editor once, as soon as the document may be edited.
      if (initialEdit && !editOpened.current && content.can_edit) { editOpened.current = true; setEditing(true); }
      setError(''); setConfirmed(false); setReprocessOpen(false); })
    .catch(err => { if (!editingRef.current) setPreview(null); setError(portalError(err, localeRef.current)); }), [id, initialEdit]);
  useEffect(() => { void load(); }, [load]);
  // Saved tags are stamped into the snapshot (canonical_snapshot): take over its new markdown and
  // hash, or a release/reprocess with the old hash answers 409.
  const refreshSnapshot = useCallback(() => {
    apiJson<DocumentPreview>(`/api/v1/portal/documents/${encodeURIComponent(id)}`)
      .then(content => setPreview(current => current && current.id === content.id ? { ...current, markdown: content.markdown, markdown_sha256: content.markdown_sha256 } : current))
      .catch(() => undefined);
  }, [id]);
  // A finding picked in the release panel scrolls to its line once the line view is rendered.
  useEffect(() => { if (highlight && jumpTo.current) { document.getElementById(jumpTo.current)?.scrollIntoView?.({ block: 'center' }); jumpTo.current = null; } }, [highlight, jumpTick]);
  // Opened from a scrolled list (or via previous/next): start at the top of the document.
  useEffect(() => { document.documentElement.scrollTop = 0; }, []);
  // Images (artifacts/…) and the open review queue for previous/next; both are optional extras.
  useEffect(() => {
    // A password-protected job answers 401 here: that must not log the (valid) session out.
    apiJson<{ items?: JobArtifact[] }>(`/api/v1/jobs/${encodeURIComponent(id)}/artifacts`, { skipAuthRedirect: true })
      .then(page => setArtifacts(page.items ?? []))
      .catch(() => setArtifacts([]));
    loadReviewQueue()
      .then(setQueue)
      .catch(() => setQueue({ ids: [], total: 0 }));
  }, [id]);
  useEffect(() => { if (reprocessStarted) startedHeading.current?.focus(); }, [reprocessStarted]);
  async function release() {
    if (saving || deciding || reprocessOpen || reprocessStarted || !preview || !confirmed || !preview.can_release || !config?.publication_configured) return;
    setSaving(true); setError('');
    try {
      const publication = await apiJson<Publication>(`/api/v1/portal/documents/${encodeURIComponent(id)}/release`, jsonBody({ markdown_sha256: preview.markdown_sha256, ...(preview.quality_grade?.toUpperCase() === 'C' ? { accept_quality_warning: true } : {}) }));
      setPreview({ ...preview, release: publication }); setConfirmed(false);
    } catch (err) { setConfirmed(false); setError(portalError(err, locale)); } finally { setSaving(false); }
  }
  async function retry() {
    if (saving || !preview?.release) return;
    setSaving(true); setError('');
    try { const publication = await apiJson<Publication>(`/api/v1/portal/releases/${preview.release.id}/retry`, { method: 'POST' }); setPreview({ ...preview, release: publication }); }
    catch (err) { setError(portalError(err, locale)); } finally { setSaving(false); }
  }
  async function reindex() {
    if (saving || !preview?.release) return;
    setSaving(true); setError('');
    try {
      const publication = await reindexPortalDocument(id);
      setPreview({ ...preview, release: publication });
      setConfirmReindex(false);
    } catch (err) { setError(portalError(err, locale)); } finally { setSaving(false); }
  }
  async function decide(action: 'skip' | 'park' | 'unskip') {
    if (saving || deciding || !preview) return;
    setDeciding(action); setError('');
    try {
      const updated = await { skip: skipPortalDocument, park: parkPortalDocument, unskip: unskipPortalDocument }[action](id);
      setPreview({ ...preview, review_decision: updated.review_decision });
    } catch (err) { setError(portalError(err, locale)); } finally { setDeciding(null); }
  }
  async function downloadDiagnostics() {
    if (downloadingDiagnostics || !preview?.release || user?.role !== 'admin') return;
    setDownloadingDiagnostics(true); setError('');
    try {
      const filename = `${markdownDownloadName(preview.original_filename).slice(0, -3)}-indexing-diagnostics.json`;
      await downloadPortalFile(`/api/v1/portal/documents/${encodeURIComponent(id)}/indexing-diagnostics`, filename, locale);
    } catch (err) { setError(portalError(err, locale)); } finally { setDownloadingDiagnostics(false); }
  }
  async function reprocess(profileId: string) {
    if (saving || reprocessStarted || !preview?.can_reprocess || preview.release) return;
    setSaving(true); setConfirmed(false); setError('');
    try {
      await apiJson(`/api/v1/portal/documents/${encodeURIComponent(id)}/reprocess`, jsonBody({
        profile_id: profileId, markdown_sha256: preview.markdown_sha256,
      }));
      // The previous preview must disappear as soon as its replacement is queued.
      setReprocessStarted(true); setReprocessOpen(false);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409
        ? t('portal.reviews.reprocessConflict')
        : portalError(err, locale));
    } finally { setSaving(false); }
  }
  const { items: indexingItems } = useIndexingStatus(preview?.release ? [id] : []);
  const live = indexingItems[id];
  const state = preview && documentState(preview, live, locale);
  const releaseStatus = preview?.release ? currentReleaseStatus(preview.release, live) : null;
  const delivery = releaseStatus?.delivery ?? null;
  const deliveryFailed = delivery === 'failed' && releaseStatus?.indexing?.state !== 'superseded';
  const deliveryError = (live?.release && live.release.id === preview?.release?.id ? live.release : preview?.release)?.error_message;
  const indexingFailed = releaseStatus?.indexing?.state === 'failed';
  const queueIds = queue?.ids ?? null;
  const position = queueIds ? queueIds.indexOf(id) : -1;
  const previousId = queueIds && position > 0 ? queueIds[position - 1] : null;
  // Outside the queue (already decided, or opened from "all"): continue with the first open document.
  const nextId = queueIds ? (position >= 0 ? queueIds[position + 1] : queueIds[0]) ?? null : null;
  const findings = preview?.quality?.findings ?? [];
  const decided = Boolean(preview?.release) || preview?.review_decision === 'skipped' || preview?.review_decision === 'parked';
  return <PortalPage title={preview?.original_filename || t('portal.reviews.detailTitleFallback')} description={t('portal.reviews.detailDescription')} eyebrow={t('portal.reviews.detailEyebrow')} actions={!reprocessStarted && <Button variant="outline" disabled={saving} onClick={load}>{t('portal.reviews.reloadAction')}</Button>}>
    <div className="portal-review-nav">
      <BackLink fallbackHref="/reviews" fallbackLabel={t('portal.reviews.backLink')} className="portal-back" />
      {Boolean(queueIds?.length) && <nav aria-label={t('portal.reviews.queueAria')}>
        {position >= 0 && <span>{t('portal.reviews.queuePosition', { current: position + 1, total: queue!.total })}</span>}
        {previousId && <Link replace className={buttonVariants({ variant: 'outline', size: 'sm' })} href={`/reviews/${encodeURIComponent(previousId)}`}>{t('portal.reviews.previous')}</Link>}
        {nextId && nextId !== id && <Link replace className={buttonVariants({ variant: 'outline', size: 'sm' })} href={`/reviews/${encodeURIComponent(nextId)}`}>{t('portal.reviews.next')}</Link>}
      </nav>}
    </div>
    {error && <Notice error action={load}>{error}</Notice>}
    {!preview && !error && <Notice>{t('portal.reviews.loadingDetail')}</Notice>}
    {reprocessStarted && <section className="portal-panel portal-form-panel" aria-labelledby="reprocess-started-title">
      <RefreshCw size={26} aria-hidden="true" className="mb-4" />
      <h2 id="reprocess-started-title" tabIndex={-1} ref={startedHeading}>{t('portal.reviews.reprocessStartedHeading')}</h2>
      <p className="mt-4">{t('portal.reviews.reprocessStartedBody1')}</p>
      <p className="mt-3">{t('portal.reviews.reprocessStartedBody2')}</p>
      <div className="portal-form-actions"><Link href="/documents?stand=processing" className={buttonVariants()}>{t('portal.reviews.viewProcessing')}</Link><Link href="/reviews" className={buttonVariants({ variant: 'ghost' })}>{t('portal.reviews.backToReview')}</Link></div>
    </section>}
    {preview && !reprocessStarted && <><div className="portal-context-bar"><Link href={`/knowledge/${preview.collection_id}`}>{preview.collection_name}</Link><span aria-live="polite" className={`portal-badge portal-badge-${state?.tone}`}>{state?.label}</span></div>
      <div className="portal-review-grid"><article className="portal-panel portal-preview"><div className="flex flex-wrap items-start justify-between gap-3"><h2>{editing ? t('portal.reviews.editHeading') : preview.release ? t('portal.reviews.releasedHeading') : t('portal.reviews.processedHeading')}</h2><div className="flex flex-wrap gap-2">{findings.length > 0 && !editing && <Button variant="outline" size="sm" aria-pressed={highlight} onClick={() => setHighlight(value => !value)}><TriangleAlert size={15} />{t('portal.reviews.highlight.toggle', { count: findings.length })}</Button>}{preview.can_edit && !editing && <Button variant="outline" size="sm" onClick={() => { setEditing(true); setError(''); }}><Pencil size={15} />{t('portal.reviews.editAction')}</Button>}</div></div>
        {editing ? <MarkdownEditor preview={preview} artifacts={artifacts} onCancel={() => setEditing(false)} onSaved={result => {
          setEditing(false);
          // A released document gets a new version: continue on that one.
          if (result.document_id !== preview.id) router.push(`/reviews/${encodeURIComponent(result.document_id)}`);
          else void load();
        }} /> : <><p className="portal-field-hint">{t('portal.reviews.previewHint')}</p>{highlight && findings.length > 0 ? <HighlightedMarkdown markdown={preview.markdown} findings={findings} /> : <MarkdownView markdown={preview.markdown} jobId={preview.id} artifacts={artifacts} />}</>}</article>
      <aside className="portal-panel portal-release-panel"><ShieldCheck size={27} /><h2>{reprocessOpen ? t('portal.reviews.reprocessHeading') : t('portal.reviews.releaseHeading')}</h2>
        {decided && nextId && nextId !== id && <Link replace className={buttonVariants({ className: 'mb-5 w-full' })} href={`/reviews/${encodeURIComponent(nextId)}`}>{t('portal.reviews.nextAfterDecision')}</Link>}
        <dl><dt>{t('portal.reviews.qualityLabel')}</dt><dd>{preview.quality_grade ? t('portal.documents.grade', { grade: preview.quality_grade }) : t('portal.reviews.noAutoRating')}</dd><dt>{t('portal.reviews.originLabel')}</dt><dd>{preview.source?.url ? <a href={preview.source.url} target="_blank" rel="noopener noreferrer">{originLabel(preview.source)}</a> : preview.source?.path ? `${originLabel(preview.source)}: ${preview.source.path}` : preview.source ? originLabel(preview.source) : ''}{provenance(preview, t, locale).map(line => <span key={line} className="block text-[13px] text-[var(--muted)]">{line}</span>)}</dd><dt>{t('portal.documents.columnAdded')}</dt><dd>{dateLabel(preview.created_at, locale)}</dd></dl>
        <details className="portal-quality-reason"><summary>{preview.quality_grade ? t('portal.reviews.whyGrade', { grade: preview.quality_grade }) : t('portal.reviews.whyNoGrade')}</summary>
          {preview.quality ? <>
            <ul>
              <li>{t('portal.reviews.quality.ocrConfidenceLabel')}{preview.quality.signals.ocr_confidence != null ? t('portal.reviews.quality.measured', { pct: Math.round(preview.quality.signals.ocr_confidence * 100), sample: formatNumber(preview.quality.signals.confidence_sample_size) }) : t('portal.reviews.quality.unmeasured')}</li>
              <li>{t('portal.reviews.quality.structureQuality', { pct: Math.round(preview.quality.signals.structure_quality * 100) })}</li>
              <li>{t('portal.reviews.quality.textQuality', { pct: Math.round(preview.quality.signals.text_quality * 100), noise: Math.round(preview.quality.signals.noise_penalty * 100) })}</li>
              <li>{t('portal.reviews.quality.fieldCheck', { count: preview.quality.issues.length })}{preview.quality.issues.length > 0 ? `: ${preview.quality.issues.join(', ')}` : ''}</li>
            </ul>
            <p>{t('portal.reviews.quality.thresholds', { a: Math.round(preview.quality.thresholds.A * 100), b: Math.round(preview.quality.thresholds.B * 100) })}</p>
            <p>{t('portal.reviews.quality.overallScoreLabel')}{preview.quality.score != null ? t('portal.reviews.quality.overallScoreValue', { pct: Math.round(preview.quality.score * 100) }) : t('portal.reviews.quality.unknown')}</p>
          </> : <p>{t('portal.reviews.quality.noAutoRatingReason', { reason: qualityMissingReasonText(preview.quality_missing_reason, locale) })}</p>}
          <QualityGradeLegend />
        </details>
        <FindingsList markdown={preview.markdown} findings={findings} onJump={anchor => { jumpTo.current = anchor; setHighlight(true); setJumpTick(value => value + 1); }} />
        <DocumentAnalysisPanel id={id} configured={Boolean(config?.analysis_configured)} />
        {preview.quality_grade?.trim().toUpperCase() === 'C' ? <Notice>{t('portal.reviews.noticeGradeC')}</Notice> : preview.quality_recommendation?.trim().toLowerCase() === 'block' && <Notice error>{t('portal.reviews.noticeBlocked')}</Notice>}
        {(!preview.quality_recommendation || preview.quality_recommendation.trim().toLowerCase() === 'warn') && <Notice>{t('portal.reviews.noticeWarn')}</Notice>}
        {preview.release ? <><div className="portal-release-receipt"><CheckCheck size={23} /><strong>{t('portal.reviews.releaseSaved')}</strong><span>{dateLabel(preview.release.created_at, locale)}</span>{preview.release.released_by && <span>{t('portal.documents.releasedBy', { name: preview.release.released_by })}</span>}</div><p>{t('portal.reviews.releaseImmutable')}</p>{deliveryFailed && <><Notice error>{t('portal.reviews.deliveryFailedNotice')}{deliveryError && <> {t('portal.reviews.deliveryFailedReason', { reason: backendText(deliveryError, locale) })}</>}</Notice>{preview.can_release && <Button disabled={saving} onClick={retry}>{t('portal.reviews.retryDelivery')}</Button>}</>}<IndexingProgress release={preview.release} live={live} />{preview.can_release && (confirmReindex ? <div className="flex flex-wrap gap-2"><Button variant="outline" disabled={saving} onClick={() => setConfirmReindex(false)}>{t('common.cancel')}</Button><Button variant={indexingFailed ? 'default' : 'outline'} disabled={saving} onClick={() => void reindex()}><RefreshCw size={16} />{saving ? t('portal.reviews.reindexTriggering') : t('portal.reviews.reindexConfirmYes')}</Button></div> : <Button className="w-full" variant={indexingFailed ? 'default' : 'outline'} disabled={saving} onClick={() => setConfirmReindex(true)}><RefreshCw size={16} />{t('portal.spaces.reindexConfirm')}</Button>)}</> : preview.review_decision === 'skipped' ? <>
          <p className="portal-field-hint">{t('portal.reviews.skippedHint')}</p>
          <Button className="w-full" variant="outline" disabled={saving || Boolean(deciding)} onClick={() => void decide('unskip')}>{deciding === 'unskip' ? t('portal.reviews.unskipping') : t('portal.reviews.unskip')}</Button>
        </> : reprocessOpen ? <ReprocessForm currentProfileId={preview.profile_id} busy={saving} onSubmit={reprocess} onCancel={() => { setReprocessOpen(false); setError(''); }} /> : <>
          {preview.review_decision === 'parked' && <p className="portal-field-hint">{t('portal.reviews.parkedHint')}</p>}
          {!config?.publication_configured && <Notice>{t('portal.reviews.publicationNotConfigured')}</Notice>}
          {!preview.can_release && preview.quality_recommendation !== 'block' && <p className="portal-field-hint">{t('portal.reviews.releasePermissionHint')}</p>}
          {/* The three decisions, in this order: release, park, don't release. */}
          <label className="portal-choice portal-approval"><input type="checkbox" checked={confirmed} disabled={saving || !preview.can_release || !config?.publication_configured} onChange={event => setConfirmed(event.target.checked)} />{preview.quality_grade?.toUpperCase() === 'C' ? t('portal.reviews.confirmGradeC') : t('portal.reviews.confirmDefault')}</label>
          <Button className="w-full" disabled={saving || Boolean(deciding) || !confirmed || !preview.can_release || !config?.publication_configured} onClick={release}>{saving ? t('portal.reviews.releasing') : t('portal.reviews.releaseAction')}</Button>
          {preview.can_release && (preview.review_decision === 'parked'
            ? <Button className="w-full" variant="outline" disabled={saving || Boolean(deciding)} onClick={() => void decide('unskip')}>{deciding === 'unskip' ? t('portal.reviews.unskipping') : t('portal.reviews.unskip')}</Button>
            : <Button className="w-full" variant="outline" disabled={saving || Boolean(deciding)} onClick={() => void decide('park')}><PauseCircle size={16} />{deciding === 'park' ? t('portal.reviews.parking') : t('portal.reviews.parkAction')}</Button>)}
          {preview.can_release && <Button className="w-full" variant="outline" disabled={saving || Boolean(deciding)} onClick={() => void decide('skip')}><Ban size={16} />{deciding === 'skip' ? t('portal.reviews.skipping') : t('portal.reviews.skipAction')}</Button>}
          {/* Tools, visually apart from the three decisions above. */}
          {(preview.can_reprocess || preview.can_benchmark || !deleting) && <div className="mt-4 grid gap-2 border-t border-[var(--line)] pt-4">
            {preview.can_reprocess && <Button className="w-full" variant="outline" disabled={saving} onClick={() => { setReprocessOpen(true); setConfirmed(false); setError(''); }}><RefreshCw size={16} />{t('portal.reviews.reprocessTrigger')}</Button>}
            {preview.can_benchmark && <BenchmarkTrigger id={id} className="w-full" />}
            {!deleting && <Button className="w-full" variant="ghost" disabled={saving} onClick={() => setDeleting(true)}><Trash2 size={16} />{t('portal.reviews.deleteDocument')}</Button>}
          </div>}
        </>}
        {/* Re-keyed on every load, so a reload replaces what the panel changed locally. */}
        <DocumentReviewPanel key={loads} jobId={id} review={preview.review} classification={preview.classification} tags={preview.tags} tagsReadOnly={editing} collectionId={preview.collection_id} onTagsSaved={refreshSnapshot} released={Boolean(preview.release)} canManage={preview.can_release || Boolean(preview.can_edit)} />
        <TechnicalDetailsButton jobId={id} className="w-full" onJobChanged={load} extraActions={preview.release && user?.role === 'admin' ? <Button className="w-full whitespace-normal h-auto py-3" variant="outline" disabled={downloadingDiagnostics} onClick={() => void downloadDiagnostics()}><Download size={16} />{downloadingDiagnostics ? t('portal.reviews.diagnosticsDownloading') : t('portal.reviews.diagnosticsDownload')}</Button> : undefined} />
      </aside></div></>}
    {deleting && preview && <ConfirmDialog title={t('portal.reviews.deleteDocument')} body={<p>{t('portal.reviews.deleteDialogBodyPrefix')} <strong className="text-slate-950">{preview.original_filename}</strong> {t('portal.reviews.deleteDialogBodySuffix')}</p>} confirmLabel={t('portal.reviews.deleteDocument')} onClose={() => setDeleting(false)} onConfirm={async () => { await apiSend(`/api/v1/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }); router.replace('/reviews'); router.refresh(); }} />}
  </PortalPage>;
}
