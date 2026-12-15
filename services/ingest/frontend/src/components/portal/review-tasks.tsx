'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import {
  ArrowLeft, ArrowRight, Bot, CheckCheck, CircleQuestionMark, Clock, FileText, GitCompare, Info, LoaderCircle, MessageSquareX, RefreshCw, Sparkles, UserCheck, Users, X, CircleX,
} from 'lucide-react';

import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { useAuth } from '@/lib/auth-context';
import { loadWritableSpaces, portalError, type KnowledgeSpace } from '@/lib/portal';
import {
  FEEDBACK_RATINGS, QUALITY_FEEDBACK_PAGE_SIZE, REVIEW_TASK_KINDS, REVIEW_TASK_ORIGIN_KINDS, REVIEW_TASK_PAGE_SIZE, REVIEW_TASK_STATUSES, REVIEW_TASKS_CHANGED_EVENT,
  aiCheckDetails, contradictionDetails, feedbackDetails, gapDetails, highlightSegments, isActiveTask, loadQualityFeedback, loadQualitySummary, loadReviewTask, loadReviewTasks,
  originCount, reviewDueDetails, reviewTaskOrigin, runContradictionAiCheck, updateReviewTask,
  type AiCheckVerdict, type ContradictionPair, type FeedbackRating, type QualityFeedbackPage, type QualitySummary, type ReviewTask, type ReviewTaskDocumentRef,
  type ReviewTaskKind, type ReviewTaskOrigin, type ReviewTaskPage, type ReviewTaskStatus, type ReviewTaskStatusFilter, type ReviewTaskUpdate,
} from '@/lib/review-tasks';
import { useI18n } from '@/i18n/provider';
import type { MessageKey } from '@/i18n/messages';
import { EmptyState, Notice, PortalPage } from './shared';
import { backendText } from '@/i18n/backend';

/**
 * 'Prüfaufgaben' (/pruefaufgaben): the knowledge owners' inbox of review
 * tasks -- knowledge gaps from unanswered chat questions, negative answer
 * feedback, due document reviews and possible contradictions between two
 * documents (lib/review-tasks.ts, backend app/api/review_tasks.py). A quality
 * summary strip over the last 90 days sits on top; every tile is a button:
 * the rating tiles open the 'Rückmeldungen' view (the ratings themselves),
 * the others filter the task list. Tabs split the list by origin -- signals
 * of chat users vs. findings of Weave's automatic checks. The list opens a
 * detail panel with kind-specific details and the actions Übernehmen /
 * Erledigt / Verwerfen. The chat side is anonymous: no detail names a chat user.
 * The ratings view also has a page of its own: FeedbackPage (/rueckmeldungen).
 */

type T = (key: MessageKey, vars?: Record<string, string | number>) => string;

const KIND_LABEL: Record<ReviewTaskKind, MessageKey> = {
  knowledge_gap: 'portal.reviewTasks.kind.knowledge_gap',
  answer_feedback: 'portal.reviewTasks.kind.answer_feedback',
  review_due: 'portal.reviewTasks.kind.review_due',
  contradiction: 'portal.reviewTasks.kind.contradiction',
};
const STATUS_LABEL: Record<ReviewTaskStatus, MessageKey> = {
  open: 'portal.reviewTasks.status.open',
  in_progress: 'portal.reviewTasks.status.in_progress',
  done: 'portal.reviewTasks.status.done',
  dismissed: 'portal.reviewTasks.status.dismissed',
};
const STATUS_TONE: Record<ReviewTaskStatus, string> = { open: 'warning', in_progress: 'working', done: 'success', dismissed: 'neutral' };
const ORIGIN_LABEL: Record<ReviewTaskOrigin, MessageKey> = { user: 'portal.reviewTasks.origin.user', automatic: 'portal.reviewTasks.origin.automatic' };
const ORIGIN_TAB_LABEL: Record<ReviewTaskOrigin | '', MessageKey> = {
  '': 'portal.reviewTasks.origin.tabAll', user: 'portal.reviewTasks.origin.tabUser', automatic: 'portal.reviewTasks.origin.tabAutomatic',
};
const RATING_LABEL: Record<FeedbackRating, MessageKey> = {
  helpful: 'portal.reviewTasks.feedback.helpful', wrong: 'portal.reviewTasks.feedback.wrong', outdated: 'portal.reviewTasks.feedback.outdated',
};
const RATING_TONE: Record<FeedbackRating, string> = { helpful: 'success', wrong: 'error', outdated: 'warning' };
const VERDICT_LABEL: Record<AiCheckVerdict, MessageKey> = {
  contradiction: 'portal.reviewTasks.aiCheck.verdict.contradiction',
  no_contradiction: 'portal.reviewTasks.aiCheck.verdict.no_contradiction',
  unclear: 'portal.reviewTasks.aiCheck.verdict.unclear',
};
const VERDICT_TONE: Record<AiCheckVerdict, string> = { contradiction: 'error', no_contradiction: 'success', unclear: 'warning' };
const KIND_ICON: Record<ReviewTaskKind, typeof CircleQuestionMark> = { knowledge_gap: CircleQuestionMark, answer_feedback: MessageSquareX, review_due: Clock, contradiction: GitCompare };

const QUESTION_KIND: ReviewTaskKind = 'knowledge_gap';
/** Title of a knowledge gap whose question is not known (backend services/quality_tasks.py). */
const NO_QUESTION_TITLE = 'Unbeantwortete Frage';
/** The title the backend composed, in the UI language; a knowledge gap is titled with the question as it was asked. */
function taskTitle(task: Pick<ReviewTask, 'kind' | 'title'>): string {
  return task.kind === QUESTION_KIND && task.title !== NO_QUESTION_TITLE ? task.title : backendText(task.title);
}

/** The notes the backend closes tasks of a kind with (services/document_freshness.py, quality_tasks.py); every other note was typed by a person. */
const AUTOMATIC_NOTES: Record<ReviewTaskKind, string[]> = {
  knowledge_gap: ['zurückgezogen'],
  answer_feedback: ['zurückgezogen'],
  review_due: ['Neue Version freigegeben', 'Als geprüft bestätigt', 'Prüfung nicht mehr fällig'],
  contradiction: ['zurückgezogen'],
};
const taskNote = (task: Pick<ReviewTask, 'kind'>, note: string) =>
  AUTOMATIC_NOTES[task.kind as ReviewTaskKind]?.includes(note) ? backendText(note) : note;

const kindLabel = (t: T, kind: string) => (kind in KIND_LABEL ? t(KIND_LABEL[kind as ReviewTaskKind]) : kind);
const statusLabel = (t: T, status: string) => (status in STATUS_LABEL ? t(STATUS_LABEL[status as ReviewTaskStatus]) : status);
const statusTone = (status: string) => STATUS_TONE[status as ReviewTaskStatus] ?? 'neutral';
const documentHref = (document: ReviewTaskDocumentRef) => `/reviews/${encodeURIComponent(document.job_id)}`;
const ratingLabel = (t: T, rating: string) => (rating in RATING_LABEL ? t(RATING_LABEL[rating as FeedbackRating]) : rating);
const ratingTone = (rating: string) => RATING_TONE[rating as FeedbackRating] ?? 'neutral';

function notifyChanged() {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(REVIEW_TASKS_CHANGED_EVENT));
}

/** URL params of /pruefaufgaben; `ansicht=rueckmeldungen` (+ `bewertung=helpful|wrong|outdated`) opens the ratings view. */
export type ReviewTasksInitialFilters = { aufgabe?: string; art?: string; status?: string; bereich?: string; ansicht?: string; bewertung?: string };
type View = 'tasks' | 'feedback';
/** The summary tiles: the three ratings, unanswered questions, open tasks. */
type TileKey = FeedbackRating | 'unanswered' | 'tasks';
const ORIGIN_TABS: (ReviewTaskOrigin | '')[] = ['', 'user', 'automatic'];

function initialStatus(value?: string): ReviewTaskStatusFilter {
  return value === 'active' || REVIEW_TASK_STATUSES.includes(value as ReviewTaskStatus) ? value as ReviewTaskStatusFilter : 'active';
}
function initialKind(value?: string): ReviewTaskKind | '' {
  return REVIEW_TASK_KINDS.includes(value as ReviewTaskKind) ? value as ReviewTaskKind : '';
}
function initialRating(value?: string): FeedbackRating | '' {
  return FEEDBACK_RATINGS.includes(value as FeedbackRating) ? value as FeedbackRating : '';
}

export function ReviewTasks({ initial = {} }: { initial?: ReviewTasksInitialFilters }) {
  const { t, locale, formatNumber } = useI18n();
  // A deep-linked task always shows in the task view.
  const [view, setView] = useState<View>(() => (initial.ansicht === 'rueckmeldungen' && !initial.aufgabe ? 'feedback' : 'tasks'));
  const [rating, setRating] = useState<FeedbackRating | ''>(() => initialRating(initial.bewertung));
  const [feedbackPage, setFeedbackPage] = useState(1);
  const [origin, setOrigin] = useState<ReviewTaskOrigin | ''>('');
  const [status, setStatus] = useState<ReviewTaskStatusFilter>(() => initialStatus(initial.status));
  const [kind, setKind] = useState<ReviewTaskKind | ''>(() => initialKind(initial.art));
  const [collectionId, setCollectionId] = useState(initial.bereich ?? '');
  const [page, setPage] = useState(1);
  const [spaces, setSpaces] = useState<KnowledgeSpace[]>([]);
  const [tasks, setTasks] = useState<ReviewTaskPage | null>(null);
  const [summary, setSummary] = useState<QualitySummary | null>(null);
  const [error, setError] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(initial.aufgabe ?? null);
  const requestId = useRef(0);
  const summaryRequestId = useRef(0);
  const listRef = useRef<HTMLUListElement>(null);
  const listHeadingRef = useRef<HTMLHeadingElement>(null);
  // Set by the ratings view's back button: the list heading takes focus once the task view is rendered again.
  const focusListHeading = useRef(false);

  // Only the newest request may update the list (filters can change faster than responses arrive).
  const load = useCallback(() => {
    const current = ++requestId.current;
    return loadReviewTasks({ status, kind, origin, collectionId: collectionId || undefined, page })
      .then(result => {
        if (current !== requestId.current) return;
        setTasks(result);
        setError('');
        // A page past the end (tasks closed meanwhile): step back to the last page that has tasks.
        if (!result.items.length && page > 1) setPage(Math.max(1, Math.min(page - 1, Math.ceil(result.total / REVIEW_TASK_PAGE_SIZE))));
      })
      .catch(reason => { if (current === requestId.current) setError(portalError(reason, locale)); });
  }, [status, kind, origin, collectionId, page, locale]);

  // Same guard for the summary: a slow response for a previous space must not overwrite the current one.
  const loadSummary = useCallback(() => {
    const current = ++summaryRequestId.current;
    loadQualitySummary(collectionId || undefined)
      .then(result => { if (current === summaryRequestId.current) setSummary(result); })
      .catch(() => { if (current === summaryRequestId.current) setSummary(null); });
  }, [collectionId]);

  // The task list loads only while it is shown (and again when the user comes back to it).
  useEffect(() => { if (view === 'tasks') void load(); }, [load, view]);
  useEffect(() => { loadSummary(); }, [loadSummary]);
  useEffect(() => {
    if (view !== 'tasks' || !focusListHeading.current) return;
    focusListHeading.current = false;
    listHeadingRef.current?.focus();
  }, [view]);
  useEffect(() => {
    loadWritableSpaces()
      .then(result => {
        setSpaces(result);
        // A deep-linked space (?bereich=) the caller does not maintain, or a stale id, is ignored.
        setCollectionId(current => (current && !result.some(space => space.collection_id === current) ? '' : current));
      })
      .catch(() => setSpaces([]));
  }, []);

  function changeFilter(update: () => void) {
    update();
    setPage(1);
  }

  /** The kind filter keeps only kinds of the chosen origin. */
  function changeOrigin(value: ReviewTaskOrigin | '') {
    changeFilter(() => {
      setOrigin(value);
      if (value && kind && !REVIEW_TASK_ORIGIN_KINDS[value].includes(kind)) setKind('');
    });
  }

  function changeSpace(value: string) {
    changeFilter(() => { setCollectionId(value); setSummary(null); });
    setFeedbackPage(1);
  }

  function selectTile(key: TileKey) {
    if (key === 'unanswered' || key === 'tasks') {
      setView('tasks');
      changeFilter(() => {
        setOrigin('');
        setKind(key === 'unanswered' ? 'knowledge_gap' : '');
        setStatus('active');
      });
      return;
    }
    setView('feedback');
    setRating(key);
    setFeedbackPage(1);
    setSelectedId(null);
  }

  /** Back from the ratings view: focus lands on the task list heading instead of getting lost with the removed button. */
  function backToTasks() {
    focusListHeading.current = true;
    setView('tasks');
  }

  /** "Zur Prüfaufgabe" in the ratings view: back to the tasks, with that task open. */
  function openTaskFromFeedback(taskId: string) {
    setView('tasks');
    setSelectedId(taskId);
  }

  /** A changed task replaces its row, or leaves the list when it no longer matches the status filter. */
  function onTaskChanged(task: ReviewTask) {
    const matches = status === 'active' ? isActiveTask(task) : task.status === status;
    setTasks(previous => {
      if (!previous) return previous;
      if (matches) return { ...previous, items: previous.items.map(item => (item.id === task.id ? task : item)) };
      return { ...previous, items: previous.items.filter(item => item.id !== task.id), total: Math.max(0, previous.total - 1) };
    });
    // The last row of a page left: show the previous page, or reload so tasks from later pages move up.
    if (!matches && tasks && tasks.items.length > 0 && tasks.items.every(item => item.id === task.id)) {
      if (page > 1) setPage(page - 1);
      else void load();
    }
    loadSummary();
    notifyChanged();
  }

  /** Closes the detail panel and returns focus to the row that opened it (or the list heading when that row has left). */
  function closeDetail() {
    const id = selectedId;
    setSelectedId(null);
    const row = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('.portal-review-task-open') ?? []).find(button => button.dataset.taskId === id);
    (row ?? listHeadingRef.current)?.focus();
  }

  const totalPages = tasks ? Math.max(1, Math.ceil(tasks.total / REVIEW_TASK_PAGE_SIZE)) : 1;
  const hasFilters = Boolean(kind || origin || collectionId || status !== 'active');
  const selectedFromList = tasks?.items.find(item => item.id === selectedId) ?? null;
  const activeTile: TileKey | null = view === 'feedback'
    ? rating || null
    : kind === 'knowledge_gap' && status === 'active' ? 'unanswered' : !kind && !origin && status === 'active' ? 'tasks' : null;
  const kindOptions = origin ? REVIEW_TASK_ORIGIN_KINDS[origin] : REVIEW_TASK_KINDS;
  const spaceSelect = <SpaceSelect value={collectionId} spaces={spaces} onChange={changeSpace} />;

  return (
    <PortalPage title={t('portal.reviewTasks.title')} description={t('portal.reviewTasks.description')} eyebrow={t('portal.reviewTasks.eyebrow')}>
      <QualitySummaryStrip summary={summary} active={activeTile} onSelect={selectTile} />

      {view === 'feedback' ? (
        <FeedbackView
          rating={rating}
          onRatingChange={value => { setRating(value); setFeedbackPage(1); }}
          collectionId={collectionId}
          spaceFilter={spaceSelect}
          page={feedbackPage}
          onPageChange={setFeedbackPage}
          onOpenTask={openTaskFromFeedback}
          onBack={backToTasks}
        />
      ) : (
        <>
          {error && <Notice error action={() => void load()}>{error}</Notice>}

          <div className={`portal-tasks-grid ${selectedId ? 'portal-tasks-grid-open' : ''}`}>
            <section className="portal-panel" aria-labelledby="review-tasks-list-title">
              <div className="portal-section-heading">
                <div>
                  <p className="portal-eyebrow">{t('portal.reviewTasks.listEyebrow')}</p>
                  <h2 id="review-tasks-list-title" ref={listHeadingRef} tabIndex={-1}>{t('portal.reviewTasks.listHeading')}{tasks ? ` · ${tasks.total}` : ''}</h2>
                </div>
                <Button variant="ghost" size="sm" onClick={() => { void load(); loadSummary(); }}>
                  <RefreshCw size={15} aria-hidden="true" /> {t('common.refresh')}
                </Button>
              </div>

              <div className="portal-filter-row portal-view-row portal-origin-tabs" role="group" aria-label={t('portal.reviewTasks.origin.aria')}>
                {ORIGIN_TABS.map(value => {
                  const tabCount = originCount(tasks?.kind_counts, value);
                  return (
                    <button key={value || 'all'} type="button" aria-pressed={origin === value} onClick={() => changeOrigin(value)}>
                      {value === 'user' ? <Users size={15} aria-hidden="true" /> : value === 'automatic' ? <Bot size={15} aria-hidden="true" /> : null}
                      {t(ORIGIN_TAB_LABEL[value])}
                      {tabCount !== null && <b>{formatNumber(tabCount)}</b>}
                    </button>
                  );
                })}
              </div>

              <div className="flex flex-wrap items-end gap-3 border-b border-[var(--line)] px-5 py-4">
                <label className="min-w-[160px] flex-1 text-sm font-semibold text-[var(--ink-2)]">
                  {t('portal.reviewTasks.filter.status')}
                  <select value={status} onChange={event => changeFilter(() => setStatus(event.target.value as ReviewTaskStatusFilter))}>
                    <option value="active">{t('portal.reviewTasks.status.active')}</option>
                    {REVIEW_TASK_STATUSES.map(value => <option key={value} value={value}>{statusLabel(t, value)}</option>)}
                  </select>
                </label>
                <label className="min-w-[160px] flex-1 text-sm font-semibold text-[var(--ink-2)]">
                  {t('portal.reviewTasks.filter.kind')}
                  <select value={kind} onChange={event => changeFilter(() => setKind(event.target.value as ReviewTaskKind | ''))}>
                    <option value="">{t('portal.reviewTasks.filter.allKinds')}</option>
                    {kindOptions.map(value => <option key={value} value={value}>{kindLabel(t, value)}</option>)}
                  </select>
                </label>
                {spaceSelect}
              </div>

              {tasks === null && !error ? (
                <Notice>{t('portal.reviewTasks.loading')}</Notice>
              ) : tasks?.items.length ? (
                <ul ref={listRef} className="portal-task-list" aria-label={t('portal.reviewTasks.listHeading')}>
                  {tasks.items.map(task => (
                    <TaskRow key={task.id} task={task} selected={task.id === selectedId} onSelect={() => setSelectedId(task.id)} />
                  ))}
                </ul>
              ) : tasks ? (
                <EmptyState title={hasFilters ? t('portal.reviewTasks.empty.filteredTitle') : t('portal.reviewTasks.empty.title')}>
                  {hasFilters ? t('portal.reviewTasks.empty.filteredBody') : t('portal.reviewTasks.empty.body')}
                </EmptyState>
              ) : null}
              {/* Also on an emptied page, so the user can always get back to the other pages. */}
              {tasks && (totalPages > 1 || page > 1) && (
                <nav className="portal-pagination" aria-label={t('portal.reviewTasks.paginationAria')}>
                  <span>{t('portal.reviewTasks.pageOf', { page, totalPages: Math.max(page, totalPages) })}</span>
                  <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>{t('common.back')}</Button>
                  <Button variant="outline" size="sm" disabled={page >= totalPages} onClick={() => setPage(page + 1)}>{t('common.next')}</Button>
                </nav>
              )}
            </section>

            {selectedId && (
              <TaskDetail
                key={selectedId}
                taskId={selectedId}
                fallback={selectedFromList}
                onClose={closeDetail}
                onChanged={onTaskChanged}
              />
            )}
          </div>
        </>
      )}
    </PortalPage>
  );
}

/** URL params of /rueckmeldungen: `bewertung=helpful|wrong|outdated` and `bereich=<collection id>` preset the filters. */
export type FeedbackInitialFilters = { bewertung?: string; bereich?: string };

/**
 * 'Feedbacks' (/rueckmeldungen, own sidebar entry): the same anonymous chat
 * ratings as the 'Rückmeldungen' view inside Prüfaufgaben, as a page of its
 * own so they are found without the detour over the summary tiles.
 * "Zur Prüfaufgabe" opens the task on /pruefaufgaben (?aufgabe= deep link).
 */
export function FeedbackPage({ initial = {} }: { initial?: FeedbackInitialFilters }) {
  const { t } = useI18n();
  const router = useRouter();
  const [rating, setRating] = useState<FeedbackRating | ''>(() => initialRating(initial.bewertung));
  const [collectionId, setCollectionId] = useState(initial.bereich ?? '');
  const [page, setPage] = useState(1);
  const [spaces, setSpaces] = useState<KnowledgeSpace[]>([]);

  // Same as ReviewTasks: only the spaces the caller maintains; a foreign or stale ?bereich= is ignored.
  useEffect(() => {
    loadWritableSpaces()
      .then(result => {
        setSpaces(result);
        setCollectionId(current => (current && !result.some(space => space.collection_id === current) ? '' : current));
      })
      .catch(() => setSpaces([]));
  }, []);

  return (
    <PortalPage title={t('portal.feedback.title')} description={t('portal.feedback.description')} eyebrow={t('portal.feedback.eyebrow')}>
      <FeedbackView
        rating={rating}
        onRatingChange={value => { setRating(value); setPage(1); }}
        collectionId={collectionId}
        spaceFilter={<SpaceSelect value={collectionId} spaces={spaces} onChange={value => { setCollectionId(value); setPage(1); }} />}
        page={page}
        onPageChange={setPage}
        onOpenTask={taskId => router.push(`/pruefaufgaben?${new URLSearchParams({ aufgabe: taskId })}`)}
      />
    </PortalPage>
  );
}

function SpaceSelect({ value, spaces, onChange }: { value: string; spaces: KnowledgeSpace[]; onChange: (value: string) => void }) {
  const { t } = useI18n();
  return (
    <label className="min-w-[160px] flex-1 text-sm font-semibold text-[var(--ink-2)]">
      {t('portal.reviewTasks.filter.space')}
      <select value={value} onChange={event => onChange(event.target.value)}>
        <option value="">{t('portal.reviewTasks.filter.allSpaces')}</option>
        {spaces.map(space => <option key={space.collection_id} value={space.collection_id}>{space.name || space.slug}</option>)}
      </select>
    </label>
  );
}

function QualitySummaryStrip({ summary, active, onSelect }: { summary: QualitySummary | null; active: TileKey | null; onSelect: (key: TileKey) => void }) {
  const { t, formatNumber } = useI18n();
  if (!summary) return null;
  const tiles: { key: TileKey; label: string; value: number; color: string; hint?: string }[] = [
    { key: 'helpful', label: t('portal.reviewTasks.summary.helpful'), value: summary.feedback.helpful, color: 'var(--ok)' },
    { key: 'wrong', label: t('portal.reviewTasks.summary.wrong'), value: summary.feedback.wrong, color: 'var(--err)' },
    { key: 'outdated', label: t('portal.reviewTasks.summary.outdated'), value: summary.feedback.outdated, color: 'var(--warn)' },
    { key: 'unanswered', label: t('portal.reviewTasks.summary.unanswered'), value: summary.unanswered, color: 'var(--warn)' },
    {
      key: 'tasks', label: t('portal.reviewTasks.summary.tasks'), value: summary.tasks.open + summary.tasks.in_progress, color: 'var(--accent)',
      hint: t('portal.reviewTasks.summary.tasksHint', { open: summary.tasks.open, inProgress: summary.tasks.in_progress }),
    },
  ];
  return (
    <section aria-labelledby="quality-summary-title" className="portal-quality-summary">
      <h2 id="quality-summary-title" className="portal-eyebrow">{t('portal.reviewTasks.summary.heading')}</h2>
      <div className="portal-tiles">
        {tiles.map(tile => (
          <button
            key={tile.key}
            type="button"
            className="portal-tile portal-tile-button"
            style={{ '--c': tile.color } as React.CSSProperties}
            aria-pressed={active === tile.key}
            onClick={() => onSelect(tile.key)}
          >
            <span className="portal-tile-label">{tile.label}</span>
            <strong>{formatNumber(tile.value)}</strong>
            <small>{tile.hint ?? t(tile.key === 'unanswered' || tile.key === 'tasks' ? 'portal.reviewTasks.summary.showTasks' : 'portal.reviewTasks.summary.showFeedback')}</small>
          </button>
        ))}
      </div>
      {summary.documents.length > 0 && (
        <details className="portal-quality-legend portal-quality-documents">
          <summary>{t('portal.reviewTasks.summary.documents', { count: summary.documents.length })}</summary>
          <ol>
            {summary.documents.map(document => (
              <li key={document.job_id}>
                <Link href={`/reviews/${encodeURIComponent(document.job_id)}`}>{document.title}</Link>
                <span>{t('portal.reviewTasks.summary.documentCounts', { wrong: document.wrong, outdated: document.outdated, helpful: document.helpful })}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </section>
  );
}

/** Origin badge: chat users vs. Weave's automatic checks, styled apart so the two never blur. */
function OriginBadge({ kind }: { kind: string }) {
  const { t } = useI18n();
  const origin = reviewTaskOrigin(kind);
  if (!origin) return null;
  const Icon = origin === 'user' ? Users : Bot;
  return <span className={`portal-origin-badge portal-origin-${origin}`}><Icon size={13} aria-hidden="true" />{t(ORIGIN_LABEL[origin])}</span>;
}

function TaskRow({ task, selected, onSelect }: { task: ReviewTask; selected: boolean; onSelect: () => void }) {
  const { t, formatDate } = useI18n();
  const Icon = KIND_ICON[task.kind as ReviewTaskKind] ?? CircleQuestionMark;
  const origin = reviewTaskOrigin(task.kind);
  // Red is reserved for users reporting a wrong answer; automatic findings are hints, not errors.
  const iconTone = origin === 'automatic' ? 'portal-task-icon-auto'
    : task.kind === 'answer_feedback' && feedbackDetails(task.details ?? {}).wrong > 0 ? 'portal-task-icon-err' : '';
  return (
    <li className={`portal-task portal-review-task ${origin ? `portal-review-task-${origin}` : ''} ${selected ? 'portal-review-task-selected' : ''}`}>
      <span className={`portal-task-icon ${iconTone}`} aria-hidden="true"><Icon size={18} /></span>
      <span className="portal-task-text">
        <button type="button" className="portal-review-task-open" data-task-id={task.id} aria-current={selected ? 'true' : undefined} onClick={onSelect}>
          <strong>{taskTitle(task)}</strong>
        </button>
        <small>
          {kindLabel(t, task.kind)} · {task.collection.name || task.collection.slug}
          {task.document ? ` · ${task.document.title}` : ''} · {t('portal.reviewTasks.lastSeen', { date: formatDate(task.last_seen_at) })}
          {task.assignee ? ` · ${t('portal.reviewTasks.assignedTo', { name: task.assignee.username })}` : ''}
        </small>
      </span>
      <span className="portal-review-task-meta">
        <OriginBadge kind={task.kind} />
        <span className={`portal-badge portal-badge-${statusTone(task.status)}`}>{statusLabel(t, task.status)}</span>
        {task.occurrence_count > 1 && (
          <span className="portal-pill" title={t('portal.reviewTasks.occurrences', { count: task.occurrence_count })}>
            <span aria-hidden="true">×{task.occurrence_count}</span>
            <span className="sr-only">{t('portal.reviewTasks.occurrences', { count: task.occurrence_count })}</span>
          </span>
        )}
      </span>
    </li>
  );
}

function TaskDetail({ taskId, fallback, onClose, onChanged }: {
  taskId: string; fallback: ReviewTask | null; onClose: () => void; onChanged: (task: ReviewTask) => void;
}) {
  const { t, locale, formatDate } = useI18n();
  const { user } = useAuth();
  const [task, setTask] = useState<ReviewTask | null>(fallback);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const headingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    loadReviewTask(taskId, controller.signal)
      .then(result => { setTask(result); setLoadError(''); })
      .catch(reason => { if (!controller.signal.aborted) setLoadError(portalError(reason, locale)); });
    return () => controller.abort();
  }, [taskId, locale]);

  // Move focus into the panel when it opens, so keyboard and screen-reader users land on it.
  useEffect(() => { headingRef.current?.focus(); }, []);

  async function apply(update: ReviewTaskUpdate) {
    if (!task || busy) return;
    setBusy(true);
    setActionError('');
    try {
      const updated = await updateReviewTask(task.id, update);
      setTask(updated);
      // Only done/dismiss send the note; after Übernehmen it is kept for the closing step.
      if (update.status === 'done' || update.status === 'dismissed') setNote('');
      onChanged(updated);
    } catch (reason) {
      setActionError(portalError(reason, locale));
    } finally {
      setBusy(false);
    }
  }

  const active = task ? isActiveTask(task) : false;
  const assignedToMe = Boolean(task?.assignee && user && task.assignee.id === user.id);
  const trimmedNote = note.trim();
  const taskOrigin = task ? reviewTaskOrigin(task.kind) : null;

  function onKeyDown(event: React.KeyboardEvent<HTMLElement>) {
    if (event.key !== 'Escape' || event.defaultPrevented || event.nativeEvent.isComposing) return;
    // Escape inside a filled text field must not close the panel and discard what was typed.
    const target = event.target as HTMLElement;
    if ((target instanceof HTMLTextAreaElement || target instanceof HTMLInputElement) && target.value) return;
    onClose();
  }

  return (
    <section className="portal-panel portal-review-task-detail" aria-labelledby="review-task-detail-title" onKeyDown={onKeyDown}>
      <div className="portal-section-heading">
        <div className="min-w-0">
          <p className="portal-eyebrow">
            {task ? [taskOrigin ? t(ORIGIN_LABEL[taskOrigin]) : '', kindLabel(t, task.kind)].filter(Boolean).join(' · ') : t('portal.reviewTasks.detail.eyebrow')}
          </p>
          <h2 id="review-task-detail-title" ref={headingRef} tabIndex={-1}>{task ? taskTitle(task) : t('portal.reviewTasks.loading')}</h2>
        </div>
        <Button variant="ghost" size="icon" onClick={onClose} aria-label={t('portal.reviewTasks.detail.close')}><X size={18} aria-hidden="true" /></Button>
      </div>

      {loadError && !task && <Notice error>{loadError}</Notice>}

      {task && (
        <div className="portal-review-task-body">
          <dl className="portal-review-task-facts">
            <div><dt>{t('portal.reviewTasks.detail.status')}</dt><dd><span className={`portal-badge portal-badge-${statusTone(task.status)}`}>{statusLabel(t, task.status)}</span></dd></div>
            <div><dt>{t('portal.reviewTasks.detail.space')}</dt><dd><Link href={`/knowledge/${encodeURIComponent(task.collection.id)}`}>{task.collection.name || task.collection.slug}</Link></dd></div>
            <div><dt>{t('portal.reviewTasks.detail.occurrences')}</dt><dd>{task.occurrence_count}</dd></div>
            <div><dt>{t('portal.reviewTasks.detail.firstSeen')}</dt><dd>{formatDate(task.first_seen_at)}</dd></div>
            <div><dt>{t('portal.reviewTasks.detail.lastSeen')}</dt><dd>{formatDate(task.last_seen_at)}</dd></div>
            <div><dt>{t('portal.reviewTasks.detail.assignee')}</dt><dd>{task.assignee?.username ?? t('portal.reviewTasks.detail.unassigned')}</dd></div>
            {task.resolved_at && <div><dt>{t('portal.reviewTasks.detail.resolvedAt')}</dt><dd>{formatDate(task.resolved_at)}</dd></div>}
          </dl>
          {task.resolution_note && <p className="portal-review-task-note"><strong>{t('portal.reviewTasks.detail.resolutionNote')}</strong> {taskNote(task, task.resolution_note)}</p>}

          {task.document && task.kind !== 'contradiction' && (
            <p className="portal-review-task-document">
              <FileText size={16} aria-hidden="true" />
              <Link href={documentHref(task.document)}>{task.document.title}</Link>
              <span>{t('portal.reviewTasks.detail.version', { version: task.document.document_version })}</span>
            </p>
          )}

          <KindDetails task={task} onTaskUpdated={setTask} onTaskReloaded={updated => { setTask(updated); onChanged(updated); }} />

          {active && (
            <div className="portal-review-task-actions">
              <label className="text-sm font-semibold text-[var(--ink-2)]">
                {t('portal.reviewTasks.action.noteLabel')}
                <textarea rows={2} maxLength={2000} value={note} onChange={event => setNote(event.target.value)} placeholder={t('portal.reviewTasks.action.notePlaceholder')} />
              </label>
              {actionError && <Notice error>{actionError}</Notice>}
              <div className="flex flex-wrap gap-2">
                {user && !(task.status === 'in_progress' && assignedToMe) && (
                  <Button variant="outline" size="sm" disabled={busy} onClick={() => void apply({ status: 'in_progress', assignee_id: user.id })}>
                    <UserCheck size={15} aria-hidden="true" /> {t('portal.reviewTasks.action.take')}
                  </Button>
                )}
                <Button size="sm" disabled={busy} onClick={() => void apply({ status: 'done', ...(trimmedNote ? { resolution_note: trimmedNote } : {}) })}>
                  <CheckCheck size={15} aria-hidden="true" /> {t('portal.reviewTasks.action.done')}
                </Button>
                <Button variant="ghost" size="sm" disabled={busy} onClick={() => void apply({ status: 'dismissed', ...(trimmedNote ? { resolution_note: trimmedNote } : {}) })}>
                  <CircleX size={15} aria-hidden="true" /> {t('portal.reviewTasks.action.dismiss')}
                </Button>
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

function KindDetails({ task, onTaskUpdated, onTaskReloaded }: {
  task: ReviewTask; onTaskUpdated: (task: ReviewTask) => void; onTaskReloaded: (task: ReviewTask) => void;
}) {
  switch (task.kind) {
    case 'knowledge_gap': return <GapDetails task={task} />;
    case 'answer_feedback': return <FeedbackDetails task={task} />;
    case 'review_due': return <ReviewDueDetails task={task} />;
    case 'contradiction': return <ContradictionDetails task={task} onTaskUpdated={onTaskUpdated} onTaskReloaded={onTaskReloaded} />;
    default: return null;
  }
}

function GapDetails({ task }: { task: ReviewTask }) {
  const { t, formatDate } = useI18n();
  const { questions, rewrittenQueries } = gapDetails(task.details);
  return (
    <div className="portal-review-task-section">
      <p className="portal-field-hint">{t('portal.reviewTasks.gap.hint')}</p>
      <h3>{t('portal.reviewTasks.gap.questions')}</h3>
      {questions.length ? (
        <ul className="portal-review-task-items">
          {questions.map(question => (
            <li key={question.text}>
              <span>{question.text}</span>
              <small>
                {t('portal.reviewTasks.gap.asked', { count: question.count })}
                {question.created_at ? ` · ${formatDate(question.created_at)}` : ''}
              </small>
            </li>
          ))}
        </ul>
      ) : <p className="portal-field-hint">{t('portal.reviewTasks.gap.noQuestions')}</p>}
      {rewrittenQueries.length > 0 && (
        <>
          <h3>{t('portal.reviewTasks.gap.rewrittenQueries')}</h3>
          <ul className="portal-review-task-items">{rewrittenQueries.map(query => <li key={query}><span>{query}</span></li>)}</ul>
        </>
      )}
      <Link className="portal-inline-link" href="/sources/new">{t('portal.reviewTasks.gap.addSource')} <ArrowRight size={14} aria-hidden="true" /></Link>
    </div>
  );
}

function FeedbackDetails({ task }: { task: ReviewTask }) {
  const { t, formatDate } = useI18n();
  const { wrong, outdated, samples } = feedbackDetails(task.details);
  return (
    <div className="portal-review-task-section">
      <p className="portal-review-task-counts">
        <span className="portal-pill portal-pill-err">{t('portal.reviewTasks.feedback.wrongCount', { count: wrong })}</span>
        <span className="portal-pill">{t('portal.reviewTasks.feedback.outdatedCount', { count: outdated })}</span>
      </p>
      <h3>{t('portal.reviewTasks.feedback.samples')}</h3>
      {samples.length ? (
        <ul className="portal-review-task-items">
          {samples.map((sample, index) => (
            <li key={`${sample.created_at ?? ''}-${index}`}>
              <small>
                <span className={`portal-badge portal-badge-${ratingTone(sample.rating)}`}>{ratingLabel(t, sample.rating)}</span>
                {sample.created_at ? ` ${formatDate(sample.created_at)}` : ''}
                {sample.heading_path ? ` · ${sample.heading_path}` : ''}
              </small>
              {sample.question && <span><strong>{t('portal.reviewTasks.feedback.question')}</strong> {sample.question}</span>}
              {sample.answer_excerpt && <blockquote>{sample.answer_excerpt}</blockquote>}
              {sample.comment
                ? <span><strong>{t('portal.reviewTasks.feedback.comment')}</strong> {sample.comment}</span>
                : <small>{t('portal.reviewTasks.feedback.noComment')}</small>}
            </li>
          ))}
        </ul>
      ) : <p className="portal-field-hint">{t('portal.reviewTasks.feedback.noSamples')}</p>}
    </div>
  );
}

function ReviewDueDetails({ task }: { task: ReviewTask }) {
  const { t, formatDate } = useI18n();
  const { reviewDueAt, overdue } = reviewDueDetails(task.details);
  return (
    <div className="portal-review-task-section">
      <p>
        {t('portal.reviewTasks.reviewDue.dueAt', { date: formatDate(reviewDueAt) })}{' '}
        {overdue && <span className="portal-badge portal-badge-error">{t('portal.reviewTasks.reviewDue.overdue')}</span>}
      </p>
      <p className="portal-field-hint">{t('portal.reviewTasks.reviewDue.hint')}</p>
      {task.document && <Link className="portal-inline-link" href={documentHref(task.document)}>{t('portal.reviewTasks.reviewDue.open')} <ArrowRight size={14} aria-hidden="true" /></Link>}
    </div>
  );
}

function ContradictionDetails({ task, onTaskUpdated, onTaskReloaded }: {
  task: ReviewTask; onTaskUpdated: (task: ReviewTask) => void; onTaskReloaded: (task: ReviewTask) => void;
}) {
  const { t, locale, formatDate } = useI18n();
  const pairs = contradictionDetails(task.details);
  const aiCheck = aiCheckDetails(task.details);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState('');
  const [checkNotice, setCheckNotice] = useState('');
  const titleA = task.document?.title ?? t('portal.reviewTasks.contradiction.documentA');
  const titleB = task.related_document?.title ?? t('portal.reviewTasks.contradiction.documentB');
  const documentHeader = (document: ReviewTaskDocumentRef | null) => document
    ? <Link href={documentHref(document)}>{document.title} <span className="portal-field-hint">{t('portal.reviewTasks.detail.version', { version: document.document_version })}</span></Link>
    : <span>{t('portal.reviewTasks.contradiction.unknownDocument')}</span>;

  async function runAiCheck() {
    if (checking) return;
    setChecking(true);
    setCheckError('');
    setCheckNotice('');
    try {
      onTaskUpdated(await runContradictionAiCheck(task.id, locale));
    } catch (reason) {
      const status = reason instanceof ApiError ? reason.status : null;
      if (status === 409) {
        // New excerpts arrived during the check: show them, the user can check again.
        try {
          onTaskReloaded(await loadReviewTask(task.id));
          setCheckNotice(t('portal.reviewTasks.aiCheck.pairsChanged'));
        } catch (loadReason) {
          setCheckError(portalError(loadReason, locale));
        }
      } else {
        setCheckError(status === 503 ? t('portal.reviewTasks.aiCheck.notConfigured') : status === 502 ? t('portal.reviewTasks.aiCheck.failed') : portalError(reason, locale));
      }
    } finally {
      setChecking(false);
    }
  }

  return (
    <div className="portal-review-task-section">
      <p className="portal-contradiction-hint"><Info size={16} aria-hidden="true" /><span>{t('portal.reviewTasks.contradiction.hint')}</span></p>
      <div className="portal-contradiction-docs">
        <div><span className="portal-field-hint">{t('portal.reviewTasks.contradiction.documentA')}</span>{documentHeader(task.document)}</div>
        <div><span className="portal-field-hint">{t('portal.reviewTasks.contradiction.documentB')}</span>{documentHeader(task.related_document)}</div>
      </div>

      {pairs.length > 0 && (
        <section className="portal-ai-check" aria-labelledby="review-task-ai-check-title" aria-busy={checking}>
          <div className="portal-ai-check-head">
            <h3 id="review-task-ai-check-title"><Sparkles size={15} aria-hidden="true" /> {t('portal.reviewTasks.aiCheck.heading')}</h3>
            {aiCheck && <span className={`portal-badge portal-badge-${VERDICT_TONE[aiCheck.verdict]}`}>{t(VERDICT_LABEL[aiCheck.verdict])}</span>}
            <Button variant="outline" size="sm" disabled={checking} onClick={() => void runAiCheck()}>
              {checking ? <LoaderCircle size={15} className="animate-spin" aria-hidden="true" /> : <Sparkles size={15} aria-hidden="true" />}
              {checking ? t('portal.reviewTasks.aiCheck.running') : aiCheck ? t('portal.reviewTasks.aiCheck.rerun') : t('portal.reviewTasks.aiCheck.run')}
            </Button>
          </div>
          {checkError && <Notice error>{checkError}</Notice>}
          {checkNotice && <Notice>{checkNotice}</Notice>}
          {aiCheck ? (
            <>
              {aiCheck.summary && <p>{aiCheck.summary}</p>}
              {aiCheck.checked_at && <small>{t('portal.reviewTasks.aiCheck.checkedAt', { date: formatDate(aiCheck.checked_at, { dateStyle: 'medium', timeStyle: 'short' }) })}</small>}
              {aiCheck.verdict === 'no_contradiction' && isActiveTask(task) && <p className="portal-ai-check-dismiss">{t('portal.reviewTasks.aiCheck.dismissHint')}</p>}
            </>
          ) : <p className="portal-field-hint">{t('portal.reviewTasks.aiCheck.intro')}</p>}
        </section>
      )}

      {pairs.length ? pairs.map((pair, number) => (
        <ContradictionPairView
          key={pair.index}
          pair={pair}
          number={number + 1}
          titleA={titleA}
          titleB={titleB}
          check={aiCheck?.pairs.find(entry => entry.index === pair.index) ?? null}
        />
      )) : <p className="portal-field-hint">{t('portal.reviewTasks.contradiction.noExcerpts')}</p>}
    </div>
  );
}

function ContradictionPairView({ pair, number, titleA, titleB, check }: {
  pair: ContradictionPair; number: number; titleA: string; titleB: string;
  check: { verdict: AiCheckVerdict; explanation: string } | null;
}) {
  const { t, formatNumber } = useI18n();
  // Old pairs (stored before the check named its conflicts) only carry the bare figures of each side.
  const legacy = pair.conflicts.length === 0;
  const rows = legacy
    ? (pair.facts.length || pair.other_facts.length ? [{ label: t('portal.reviewTasks.contradiction.factsRow'), value: pair.facts.join(', ') || '–', other: pair.other_facts.join(', ') || '–' }] : [])
    : pair.conflicts.map(conflict => ({ label: conflict.label ?? '–', value: conflict.value, other: conflict.other_value }));
  const marksA = legacy ? pair.facts : pair.conflicts.map(conflict => conflict.value);
  const marksB = legacy ? pair.other_facts : pair.conflicts.map(conflict => conflict.other_value);
  const similarity = pair.similarity === null ? null : formatNumber(pair.similarity > 1 ? pair.similarity / 100 : pair.similarity, { style: 'percent', maximumFractionDigits: 0 });
  const label = t('portal.reviewTasks.contradiction.pair', { number });
  return (
    <div className="portal-contradiction-pair" role="group" aria-label={label}>
      <div className="portal-contradiction-pair-head">
        <strong>{label}</strong>
        {similarity && <span className="portal-contradiction-similarity">{t('portal.reviewTasks.contradiction.similarity', { value: similarity })}</span>}
        {check && <span className={`portal-badge portal-badge-${VERDICT_TONE[check.verdict]}`}>{t('portal.reviewTasks.aiCheck.pairVerdict', { verdict: t(VERDICT_LABEL[check.verdict]) })}</span>}
      </div>
      {check?.explanation && <p className="portal-contradiction-explanation"><Sparkles size={14} aria-hidden="true" /><span>{check.explanation}</span></p>}
      {rows.length > 0 && (
        <div className="portal-table-scroll">
          <table className="portal-table portal-contradiction-table">
            <caption className="sr-only">{t('portal.reviewTasks.contradiction.tableCaption', { number })}</caption>
            <thead>
              <tr>
                <th scope="col">{t('portal.reviewTasks.contradiction.subject')}</th>
                <th scope="col">{titleA}</th>
                <th scope="col">{titleB}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={index}>
                  <th scope="row">{row.label}</th>
                  <td>{row.value}</td>
                  <td>{row.other}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="portal-contradiction-sides">
        <ContradictionSide document={titleA} heading={pair.heading_path} excerpt={pair.excerpt} marks={marksA} />
        <ContradictionSide document={titleB} heading={pair.other_heading_path} excerpt={pair.other_excerpt} marks={marksB} />
      </div>
    </div>
  );
}

function ContradictionSide({ document, heading, excerpt, marks }: { document: string; heading: string; excerpt: string; marks: string[] }) {
  return (
    <div className="portal-contradiction-side">
      <span className="portal-contradiction-side-document">{document}</span>
      {heading && <small>{heading}</small>}
      <blockquote>
        {excerpt ? highlightSegments(excerpt, marks).map((segment, index) => (segment.mark ? <mark key={index}>{segment.text}</mark> : <span key={index}>{segment.text}</span>)) : '–'}
      </blockquote>
    </div>
  );
}

function FeedbackView({ rating, onRatingChange, collectionId, spaceFilter, page, onPageChange, onOpenTask, onBack }: {
  rating: FeedbackRating | ''; onRatingChange: (rating: FeedbackRating | '') => void;
  collectionId: string; spaceFilter: React.ReactNode;
  page: number; onPageChange: (page: number) => void;
  // Without onBack (the standalone /rueckmeldungen page) there is no "Zu den Prüfaufgaben" button.
  onOpenTask: (taskId: string) => void; onBack?: () => void;
}) {
  const { t, locale, formatDate } = useI18n();
  // Result and error belong to the filters they were loaded for; for other filters the view shows "loading", never a stale list.
  const [loaded, setLoaded] = useState<{ key: string; result: QualityFeedbackPage | null; error: string } | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const filterKey = JSON.stringify([rating, collectionId, page]);
  const current = loaded?.key === filterKey ? loaded : null;
  const result = current?.result ?? null;
  const error = current?.error ?? '';

  useEffect(() => {
    const controller = new AbortController();
    const key = JSON.stringify([rating, collectionId, page]);
    loadQualityFeedback({ rating, collectionId: collectionId || undefined, page }, controller.signal)
      .then(next => {
        setLoaded({ key, result: next, error: '' });
        // A page past the end (e.g. after a space change): step back to the last page with entries.
        if (!next.items.length && page > 1) onPageChange(Math.max(1, Math.min(page - 1, Math.ceil(next.total / QUALITY_FEEDBACK_PAGE_SIZE))));
      })
      .catch(reason => { if (!controller.signal.aborted) setLoaded({ key, result: null, error: portalError(reason, locale) }); });
    return () => controller.abort();
    // onPageChange is a state setter of the parent and stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rating, collectionId, page, locale, reloadKey]);

  const totalPages = result ? Math.max(1, Math.ceil(result.total / QUALITY_FEEDBACK_PAGE_SIZE)) : 1;
  const heading = rating ? t('portal.reviewTasks.feedbackView.headingRating', { rating: ratingLabel(t, rating) }) : t('portal.reviewTasks.feedbackView.heading');

  return (
    <section className="portal-panel" aria-labelledby="review-feedback-title">
      <div className="portal-section-heading">
        <div>
          <p className="portal-eyebrow">{t('portal.reviewTasks.feedbackView.eyebrow')}</p>
          <h2 id="review-feedback-title">{heading}{result ? ` · ${result.total}` : ''}</h2>
        </div>
        {onBack && (
          <Button variant="ghost" size="sm" onClick={onBack}>
            <ArrowLeft size={15} aria-hidden="true" /> {t('portal.reviewTasks.feedbackView.back')}
          </Button>
        )}
      </div>
      <p className="portal-field-hint px-5 pt-4">{t('portal.reviewTasks.feedbackView.hint')}</p>

      <div className="flex flex-wrap items-end gap-3 border-b border-[var(--line)] px-5 py-4">
        <label className="min-w-[160px] flex-1 text-sm font-semibold text-[var(--ink-2)]">
          {t('portal.reviewTasks.feedbackView.rating')}
          <select value={rating} onChange={event => onRatingChange(event.target.value as FeedbackRating | '')}>
            <option value="">{t('portal.reviewTasks.feedbackView.allRatings')}</option>
            {FEEDBACK_RATINGS.map(value => <option key={value} value={value}>{ratingLabel(t, value)}</option>)}
          </select>
        </label>
        {spaceFilter}
      </div>

      {error && <Notice error action={() => setReloadKey(key => key + 1)}>{error}</Notice>}
      {result === null && !error ? (
        <Notice>{t('portal.reviewTasks.feedbackView.loading')}</Notice>
      ) : result?.items.length ? (
        <ul className="portal-feedback-list" aria-label={heading}>
          {result.items.map(item => (
            <li key={item.id} className="portal-feedback-item">
              <p className="portal-feedback-meta">
                <span className={`portal-badge portal-badge-${ratingTone(item.rating)}`}>{ratingLabel(t, item.rating)}</span>
                <span>{formatDate(item.created_at)}</span>
                <span>· {item.collection.name || item.collection.slug}</span>
              </p>
              {item.question && <p><strong>{t('portal.reviewTasks.feedback.question')}</strong> {item.question}</p>}
              {item.answer_excerpt && <blockquote>{item.answer_excerpt}</blockquote>}
              {item.comment
                ? <p><strong>{t('portal.reviewTasks.feedback.comment')}</strong> {item.comment}</p>
                : <small>{t('portal.reviewTasks.feedback.noComment')}</small>}
              {item.documents.length > 0 && (
                <p className="portal-feedback-documents">
                  <FileText size={15} aria-hidden="true" />
                  <span>{t('portal.reviewTasks.feedbackView.documents')}</span>
                  {item.documents.map(document => <Link key={document.job_id} href={documentHref(document)}>{document.title}</Link>)}
                </p>
              )}
              {item.task_id && (
                <div>
                  <Button variant="outline" size="sm" onClick={() => onOpenTask(item.task_id as string)}>
                    {t('portal.reviewTasks.feedbackView.openTask')} <ArrowRight size={14} aria-hidden="true" />
                  </Button>
                </div>
              )}
            </li>
          ))}
        </ul>
      ) : result ? (
        <EmptyState title={t('portal.reviewTasks.feedbackView.emptyTitle')}>{t('portal.reviewTasks.feedbackView.emptyBody')}</EmptyState>
      ) : null}
      {result && (totalPages > 1 || page > 1) && (
        <nav className="portal-pagination" aria-label={t('portal.reviewTasks.feedbackView.paginationAria')}>
          <span>{t('portal.reviewTasks.pageOf', { page, totalPages: Math.max(page, totalPages) })}</span>
          <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => onPageChange(page - 1)}>{t('common.back')}</Button>
          <Button variant="outline" size="sm" disabled={page >= totalPages} onClick={() => onPageChange(page + 1)}>{t('common.next')}</Button>
        </nav>
      )}
    </section>
  );
}
