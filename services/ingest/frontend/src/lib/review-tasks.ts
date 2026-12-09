import { apiJson } from '@/lib/api';
import { jsonBody } from '@/lib/portal';
import type { Locale } from '@/i18n/config';

/**
 * Client of the 'Prüfaufgaben' inbox (backend: app/api/review_tasks.py,
 * schemas in app/schemas/review_tasks.py). Tasks come from anonymous chat
 * signals (unanswered questions, negative answer feedback), from the
 * document review tick (`review_due`) and from Weave-Knowledge's
 * contradiction check (`contradiction`). Nothing here identifies a chat user.
 */

export type ReviewTaskKind = 'knowledge_gap' | 'answer_feedback' | 'review_due' | 'contradiction';
export type ReviewTaskStatus = 'open' | 'in_progress' | 'done' | 'dismissed';
/** `active` = open + in_progress (the backend default). */
export type ReviewTaskStatusFilter = ReviewTaskStatus | 'active';

export const REVIEW_TASK_KINDS: ReviewTaskKind[] = ['knowledge_gap', 'answer_feedback', 'review_due', 'contradiction'];
export const REVIEW_TASK_STATUSES: ReviewTaskStatus[] = ['open', 'in_progress', 'done', 'dismissed'];
export const REVIEW_TASK_PAGE_SIZE = 25;
/** Window event the inbox fires after changing a task, so the sidebar badge refreshes at once. */
export const REVIEW_TASKS_CHANGED_EVENT = 'weave:review-tasks-changed';

export type ReviewTaskDocumentRef = { job_id: string; title: string; document_version: number };
export type ReviewTask = {
  id: string; kind: ReviewTaskKind | string; status: ReviewTaskStatus | string; title: string;
  collection: { id: string; name: string; slug: string };
  document: ReviewTaskDocumentRef | null; related_document: ReviewTaskDocumentRef | null;
  occurrence_count: number; first_seen_at: string; last_seen_at: string;
  assignee: { id: string; username: string } | null;
  resolved_at: string | null; resolution_note: string | null;
  /** Kind-specific; read through the tolerant helpers below. */
  details: Record<string, unknown>;
};
/** Counts per kind for the current status + space filter, ignoring kind/origin (tab counts). Absent from older backends. */
export type ReviewTaskKindCounts = Record<ReviewTaskKind, number>;
export type ReviewTaskPage = { items: ReviewTask[]; total: number; page: number; page_size: number; kind_counts?: ReviewTaskKindCounts };
export type ReviewTaskCount = { open: number; by_kind: Record<string, number> };
export type ReviewTaskUpdate = { status?: ReviewTaskStatus; assignee_id?: string | null; resolution_note?: string | null };
export type QualitySummary = {
  feedback: { helpful: number; wrong: number; outdated: number };
  unanswered: number;
  tasks: { open: number; in_progress: number };
  documents: { job_id: string; title: string; helpful: number; wrong: number; outdated: number }[];
};
/**
 * Where a task comes from: `user` = signals of chat users (unanswered
 * questions, answer feedback), `automatic` = found by Weave itself (due
 * reviews, the contradiction check).
 */
export type ReviewTaskOrigin = 'user' | 'automatic';
export const REVIEW_TASK_ORIGINS: ReviewTaskOrigin[] = ['user', 'automatic'];
export const REVIEW_TASK_ORIGIN_KINDS: Record<ReviewTaskOrigin, ReviewTaskKind[]> = {
  user: ['knowledge_gap', 'answer_feedback'],
  automatic: ['review_due', 'contradiction'],
};
/** Origin of a task kind; null for kinds this client does not know. */
export function reviewTaskOrigin(kind: string): ReviewTaskOrigin | null {
  return REVIEW_TASK_ORIGINS.find(origin => REVIEW_TASK_ORIGIN_KINDS[origin].includes(kind as ReviewTaskKind)) ?? null;
}
/** Tab count of an origin ('' = all) from `kind_counts`; null when the backend sent none. */
export function originCount(counts: Partial<ReviewTaskKindCounts> | undefined | null, origin: ReviewTaskOrigin | ''): number | null {
  if (!counts || typeof counts !== 'object') return null;
  const kinds = origin ? REVIEW_TASK_ORIGIN_KINDS[origin] : REVIEW_TASK_KINDS;
  return kinds.reduce((sum, kind) => sum + (typeof counts[kind] === 'number' && Number.isFinite(counts[kind]) ? counts[kind] as number : 0), 0);
}

export type ReviewTaskFilters = {
  status?: ReviewTaskStatusFilter; kind?: ReviewTaskKind | ''; origin?: ReviewTaskOrigin | ''; collectionId?: string; page?: number; pageSize?: number;
};

export function loadReviewTasks(filters: ReviewTaskFilters = {}, signal?: AbortSignal): Promise<ReviewTaskPage> {
  const params = new URLSearchParams({
    status: filters.status ?? 'active',
    page: String(filters.page ?? 1),
    page_size: String(filters.pageSize ?? REVIEW_TASK_PAGE_SIZE),
  });
  if (filters.kind) params.set('kind', filters.kind);
  if (filters.origin) params.set('origin', filters.origin);
  if (filters.collectionId) params.set('collection_id', filters.collectionId);
  return apiJson(`/api/v1/portal/review-tasks?${params}`, { cache: 'no-store', signal });
}

export function loadReviewTask(id: string, signal?: AbortSignal): Promise<ReviewTask> {
  return apiJson(`/api/v1/portal/review-tasks/${encodeURIComponent(id)}`, { cache: 'no-store', signal });
}

/** Active (open + in_progress) tasks of the caller's spaces -- the sidebar badge. */
export function loadReviewTaskCount(signal?: AbortSignal): Promise<ReviewTaskCount> {
  return apiJson('/api/v1/portal/review-tasks/count', { cache: 'no-store', signal });
}

export function updateReviewTask(id: string, update: ReviewTaskUpdate): Promise<ReviewTask> {
  return apiJson(`/api/v1/portal/review-tasks/${encodeURIComponent(id)}`, { ...jsonBody(update), method: 'PATCH' });
}

/** Last 90 days of chat feedback and unanswered questions over the caller's spaces (or one of them). */
export function loadQualitySummary(collectionId?: string, signal?: AbortSignal): Promise<QualitySummary> {
  const params = collectionId ? `?${new URLSearchParams({ collection_id: collectionId })}` : '';
  return apiJson(`/api/v1/portal/quality/summary${params}`, { cache: 'no-store', signal });
}

export type FeedbackRating = 'helpful' | 'wrong' | 'outdated';
export const FEEDBACK_RATINGS: FeedbackRating[] = ['helpful', 'wrong', 'outdated'];
export const QUALITY_FEEDBACK_PAGE_SIZE = 25;
/** One chat answer rating (anonymous: no chat user is ever named). */
export type QualityFeedbackItem = {
  id: string; rating: FeedbackRating | string; question: string | null; answer_excerpt: string | null; comment: string | null;
  created_at: string; collection: { id: string; name: string; slug: string };
  documents: ReviewTaskDocumentRef[];
  /** The active-or-latest review task this signal feeds; null for `helpful`. */
  task_id: string | null;
};
export type QualityFeedbackPage = { items: QualityFeedbackItem[]; total: number; page: number; page_size: number };
export type QualityFeedbackFilters = { rating?: FeedbackRating | ''; collectionId?: string; page?: number; pageSize?: number };

/** The ratings behind the summary tiles (same 90-day window and dedup), newest first. */
export function loadQualityFeedback(filters: QualityFeedbackFilters = {}, signal?: AbortSignal): Promise<QualityFeedbackPage> {
  const params = new URLSearchParams({ page: String(filters.page ?? 1), page_size: String(filters.pageSize ?? QUALITY_FEEDBACK_PAGE_SIZE) });
  if (filters.rating) params.set('rating', filters.rating);
  if (filters.collectionId) params.set('collection_id', filters.collectionId);
  return apiJson(`/api/v1/portal/quality/feedback?${params}`, { cache: 'no-store', signal });
}

/**
 * Asks the central chat model whether the excerpt pairs of a contradiction
 * task really contradict each other; the result is stored in
 * `details.ai_check` and the whole task comes back. `locale` is the language
 * of the model's summary and explanations. 503 = not configured, 502 = the
 * model failed, 409 = the excerpt pairs changed during the check.
 */
export function runContradictionAiCheck(id: string, locale: Locale): Promise<ReviewTask> {
  return apiJson(`/api/v1/portal/review-tasks/${encodeURIComponent(id)}/ai-check`, jsonBody({ locale }));
}

export function isActiveTask(task: Pick<ReviewTask, 'status'>): boolean {
  return task.status === 'open' || task.status === 'in_progress';
}

/* -------------------------------------------------------------------------
 * Kind-specific `details`. The backend stores them as free JSON, so every
 * reader tolerates missing or mistyped fields instead of throwing.
 * ---------------------------------------------------------------------- */

const record = (value: unknown): Record<string, unknown> => (value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {});
const text = (value: unknown): string | null => (typeof value === 'string' && value.trim() ? value.trim() : null);
const count = (value: unknown): number => (typeof value === 'number' && Number.isFinite(value) ? value : 0);
const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : []);

/** Heading paths arrive as a list of headings or a ready string; '' when absent. */
export function headingPathLabel(value: unknown): string {
  if (Array.isArray(value)) return value.filter(part => typeof part === 'string' && part.trim()).join(' › ');
  return text(value) ?? '';
}

export type GapQuestion = { text: string; count: number; created_at: string | null };
/** `knowledge_gap`: {questions:[{text, created_at, count}], rewritten_queries:[...]}. */
export function gapDetails(details: Record<string, unknown>): { questions: GapQuestion[]; rewrittenQueries: string[] } {
  const questions = list(details.questions).flatMap(entry => {
    const item = record(entry);
    const question = text(item.text);
    return question ? [{ text: question, count: Math.max(1, count(item.count)), created_at: text(item.created_at) }] : [];
  });
  const rewrittenQueries = list(details.rewritten_queries).flatMap(entry => (text(entry) ? [text(entry) as string] : []));
  return { questions, rewrittenQueries };
}

export type FeedbackSample = { rating: string; comment: string | null; question: string | null; answer_excerpt: string | null; heading_path: string; created_at: string | null };
/** `answer_feedback`: {counts:{wrong, outdated}, samples:[...] newest first}. */
export function feedbackDetails(details: Record<string, unknown>): { wrong: number; outdated: number; samples: FeedbackSample[] } {
  const counts = record(details.counts);
  const samples = list(details.samples).map(entry => {
    const item = record(entry);
    return {
      rating: text(item.rating) ?? '', comment: text(item.comment), question: text(item.question),
      answer_excerpt: text(item.answer_excerpt), heading_path: headingPathLabel(item.heading_path), created_at: text(item.created_at),
    };
  });
  return { wrong: count(counts.wrong), outdated: count(counts.outdated), samples };
}

/** `review_due`: {review_due_at, overdue}. */
export function reviewDueDetails(details: Record<string, unknown>): { reviewDueAt: string | null; overdue: boolean } {
  return { reviewDueAt: text(details.review_due_at), overdue: details.overdue === true };
}

/** One differing statement of a pair: `value` is in the task's document, `other_value` in the related one. */
export type ContradictionConflict = { label: string | null; value: string; other_value: string };
export type ContradictionPair = {
  /** Position in the stored `details.pairs` (what `ai_check.pairs[].index` refers to). */
  index: number;
  excerpt: string; other_excerpt: string; heading_path: string; other_heading_path: string;
  facts: string[]; other_facts: string[]; similarity: number | null;
  /** Empty for pairs stored before the check named its conflicts (fall back to `facts`). */
  conflicts: ContradictionConflict[];
};
/**
 * `contradiction`: up to 5 excerpt pairs of the two documents (Weave-Knowledge
 * report fields, see POST /api/v1/quality/contradictions). Read from
 * `details.pairs`, or `details.excerpts`, or the report fields directly on
 * `details` (a single pair).
 */
export function contradictionDetails(details: Record<string, unknown>): ContradictionPair[] {
  const raw = Array.isArray(details.pairs) ? details.pairs : Array.isArray(details.excerpts) ? details.excerpts : [details];
  const facts = (value: unknown) => list(value).flatMap(entry => (text(entry) ? [text(entry) as string] : typeof entry === 'number' ? [String(entry)] : []));
  return raw.flatMap((entry, index) => {
    const item = record(entry);
    const excerpt = text(item.excerpt) ?? '';
    const otherExcerpt = text(item.other_excerpt) ?? '';
    if (!excerpt && !otherExcerpt) return [];
    return [{
      index, excerpt, other_excerpt: otherExcerpt,
      heading_path: headingPathLabel(item.heading_path), other_heading_path: headingPathLabel(item.other_heading_path),
      facts: facts(item.facts), other_facts: facts(item.other_facts),
      similarity: typeof item.similarity === 'number' && Number.isFinite(item.similarity) ? item.similarity : null,
      conflicts: conflicts(item.conflicts),
    }];
  });
}

const MAX_CONFLICTS = 10;
function conflicts(value: unknown): ContradictionConflict[] {
  const surface = (entry: unknown) => text(entry) ?? (typeof entry === 'number' && Number.isFinite(entry) ? String(entry) : null);
  return list(value).flatMap(entry => {
    const item = record(entry);
    const own = surface(item.value);
    const other = surface(item.other_value);
    return own && other ? [{ label: text(item.label), value: own, other_value: other }] : [];
  }).slice(0, MAX_CONFLICTS);
}

export type AiCheckVerdict = 'contradiction' | 'no_contradiction' | 'unclear';
export const AI_CHECK_VERDICTS: AiCheckVerdict[] = ['contradiction', 'no_contradiction', 'unclear'];
export type AiCheckPair = { index: number; verdict: AiCheckVerdict; explanation: string };
export type AiCheck = { verdict: AiCheckVerdict; summary: string; pairs: AiCheckPair[]; checked_at: string | null };
const verdict = (value: unknown): AiCheckVerdict | null => (AI_CHECK_VERDICTS.includes(value as AiCheckVerdict) ? value as AiCheckVerdict : null);

/** `details.ai_check` of a contradiction task (POST .../ai-check); null when there is none or it is unreadable. */
export function aiCheckDetails(details: Record<string, unknown>): AiCheck | null {
  const check = record(details.ai_check);
  const overall = verdict(check.verdict);
  if (!overall) return null;
  const pairs = list(check.pairs).flatMap(entry => {
    const item = record(entry);
    const pairVerdict = verdict(item.verdict);
    const index = item.index;
    return pairVerdict && typeof index === 'number' && Number.isInteger(index) && index >= 0
      ? [{ index, verdict: pairVerdict, explanation: text(item.explanation) ?? '' }]
      : [];
  });
  return { verdict: overall, summary: text(check.summary) ?? '', pairs, checked_at: text(check.checked_at) };
}

export type TextSegment = { text: string; mark: boolean };
const isWordChar = (char: string | undefined) => Boolean(char && /[\p{L}\p{N}]/u.test(char));
/**
 * Splits `source` into plain and marked segments so the given values can be
 * highlighted with <mark> without injecting HTML. Matching ignores case;
 * a value is not marked inside a longer word or number ("10" not in "2010").
 * Overlaps go to the earlier, then the longer match.
 */
export function highlightSegments(source: string, values: string[]): TextSegment[] {
  if (!source) return [];
  // Lower-casing can change the length (rare Unicode cases); then match case-sensitively so positions line up.
  const caseless = (value: string) => value.toLocaleLowerCase().length === value.length;
  const fold = (value: string) => (caseless(source) && caseless(value) ? value.toLocaleLowerCase() : value);
  const matches: { start: number; end: number }[] = [];
  for (const value of new Set(values.map(entry => entry.trim()).filter(Boolean))) {
    const needle = fold(value);
    const haystack = caseless(value) ? fold(source) : source;
    for (let start = haystack.indexOf(needle); start !== -1; start = haystack.indexOf(needle, start + 1)) {
      const end = start + needle.length;
      const boundedStart = !isWordChar(needle[0]) || !isWordChar(source[start - 1]);
      const boundedEnd = !isWordChar(needle[needle.length - 1]) || !isWordChar(source[end]);
      if (boundedStart && boundedEnd) matches.push({ start, end });
    }
  }
  matches.sort((a, b) => a.start - b.start || b.end - a.end);
  const segments: TextSegment[] = [];
  let cursor = 0;
  for (const match of matches) {
    if (match.start < cursor) continue;
    if (match.start > cursor) segments.push({ text: source.slice(cursor, match.start), mark: false });
    segments.push({ text: source.slice(match.start, match.end), mark: true });
    cursor = match.end;
  }
  if (cursor < source.length) segments.push({ text: source.slice(cursor), mark: false });
  return segments;
}
