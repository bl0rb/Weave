import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import {
  aiCheckDetails, contradictionDetails, feedbackDetails, gapDetails, headingPathLabel, highlightSegments, isActiveTask, loadQualityFeedback, loadQualitySummary,
  loadReviewTask, loadReviewTaskCount, loadReviewTasks, originCount, reviewDueDetails, reviewTaskOrigin, runContradictionAiCheck, updateReviewTask,
} from './review-tasks';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn().mockResolvedValue({}) }));
const api = vi.mocked(apiJson);
const lastUrl = () => new URL(api.mock.calls.at(-1)?.[0] as string, 'http://localhost');

afterEach(() => api.mockClear());

describe('review task requests', () => {
  it('lists active tasks by default with page and page size', async () => {
    await loadReviewTasks();
    const url = lastUrl();
    expect(url.pathname).toBe('/api/v1/portal/review-tasks');
    expect(Object.fromEntries(url.searchParams)).toEqual({ status: 'active', page: '1', page_size: '25' });
  });

  it('adds kind, status, space and page only when set', async () => {
    await loadReviewTasks({ status: 'done', kind: 'contradiction', collectionId: 'c 1', page: 3, pageSize: 10 });
    expect(Object.fromEntries(lastUrl().searchParams)).toEqual({ status: 'done', page: '3', page_size: '10', kind: 'contradiction', collection_id: 'c 1' });
    await loadReviewTasks({ kind: '', origin: '', collectionId: '' });
    expect(lastUrl().searchParams.has('kind')).toBe(false);
    expect(lastUrl().searchParams.has('origin')).toBe(false);
    expect(lastUrl().searchParams.has('collection_id')).toBe(false);
    await loadReviewTasks({ origin: 'user' });
    expect(lastUrl().searchParams.get('origin')).toBe('user');
  });

  it('loads chat feedback by rating, space and page', async () => {
    await loadQualityFeedback();
    expect(lastUrl().pathname).toBe('/api/v1/portal/quality/feedback');
    expect(Object.fromEntries(lastUrl().searchParams)).toEqual({ page: '1', page_size: '25' });
    await loadQualityFeedback({ rating: 'wrong', collectionId: 'space-1', page: 2 });
    expect(Object.fromEntries(lastUrl().searchParams)).toEqual({ page: '2', page_size: '25', rating: 'wrong', collection_id: 'space-1' });
  });

  it('posts the AI check of a contradiction task', async () => {
    await runContradictionAiCheck('con/1', 'en');
    const [path, init] = api.mock.calls.at(-1) as [string, RequestInit];
    expect(path).toBe('/api/v1/portal/review-tasks/con%2F1/ai-check');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({ locale: 'en' });
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
  });

  it('encodes task ids and sends PATCH bodies as JSON', async () => {
    await loadReviewTask('a/b');
    expect(api.mock.calls.at(-1)?.[0]).toBe('/api/v1/portal/review-tasks/a%2Fb');
    await updateReviewTask('t1', { status: 'done', resolution_note: 'ok' });
    const [path, init] = api.mock.calls.at(-1) as [string, RequestInit];
    expect(path).toBe('/api/v1/portal/review-tasks/t1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(init.body as string)).toEqual({ status: 'done', resolution_note: 'ok' });
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
  });

  it('loads the count and the summary, optionally for one space', async () => {
    await loadReviewTaskCount();
    expect(api.mock.calls.at(-1)?.[0]).toBe('/api/v1/portal/review-tasks/count');
    await loadQualitySummary();
    expect(api.mock.calls.at(-1)?.[0]).toBe('/api/v1/portal/quality/summary');
    await loadQualitySummary('space-1');
    expect(api.mock.calls.at(-1)?.[0]).toBe('/api/v1/portal/quality/summary?collection_id=space-1');
  });
});

describe('origin', () => {
  it('maps kinds to user or automatic origin', () => {
    expect(reviewTaskOrigin('knowledge_gap')).toBe('user');
    expect(reviewTaskOrigin('answer_feedback')).toBe('user');
    expect(reviewTaskOrigin('review_due')).toBe('automatic');
    expect(reviewTaskOrigin('contradiction')).toBe('automatic');
    expect(reviewTaskOrigin('something_new')).toBeNull();
  });

  it('sums kind counts per origin and tolerates missing counts', () => {
    const counts = { knowledge_gap: 2, answer_feedback: 3, review_due: 4, contradiction: 5 };
    expect(originCount(counts, '')).toBe(14);
    expect(originCount(counts, 'user')).toBe(5);
    expect(originCount(counts, 'automatic')).toBe(9);
    expect(originCount({ knowledge_gap: 1 }, 'user')).toBe(1);
    expect(originCount(undefined, '')).toBeNull();
  });
});

describe('detail readers', () => {
  it('knows which statuses are active', () => {
    expect(isActiveTask({ status: 'open' })).toBe(true);
    expect(isActiveTask({ status: 'in_progress' })).toBe(true);
    expect(isActiveTask({ status: 'done' })).toBe(false);
    expect(isActiveTask({ status: 'dismissed' })).toBe(false);
  });

  it('joins heading paths and tolerates strings and junk', () => {
    expect(headingPathLabel(['Reisekosten', 'Tagegeld'])).toBe('Reisekosten › Tagegeld');
    expect(headingPathLabel(['A', 3, '', 'B'])).toBe('A › B');
    expect(headingPathLabel(' Kapitel 1 ')).toBe('Kapitel 1');
    expect(headingPathLabel(null)).toBe('');
  });

  it('reads gap questions with counts and skips malformed entries', () => {
    expect(gapDetails({
      questions: [{ text: 'Wie hoch ist das Tagegeld?', count: 3, created_at: '2026-10-01T10:00:00Z' }, { text: '' }, 'junk', { text: 'Ohne Zähler' }],
      rewritten_queries: ['tagegeld höhe', 7, ''],
    })).toEqual({
      questions: [
        { text: 'Wie hoch ist das Tagegeld?', count: 3, created_at: '2026-10-01T10:00:00Z' },
        { text: 'Ohne Zähler', count: 1, created_at: null },
      ],
      rewrittenQueries: ['tagegeld höhe'],
    });
    expect(gapDetails({})).toEqual({ questions: [], rewrittenQueries: [] });
  });

  it('reads feedback counts and samples', () => {
    const result = feedbackDetails({
      counts: { wrong: 2, outdated: 1 },
      samples: [{ rating: 'wrong', comment: ' Betrag stimmt nicht ', question: 'Q', answer_excerpt: 'A', heading_path: ['X', 'Y'], created_at: '2026-10-02T00:00:00Z' }],
    });
    expect(result.wrong).toBe(2);
    expect(result.outdated).toBe(1);
    expect(result.samples[0]).toEqual({ rating: 'wrong', comment: 'Betrag stimmt nicht', question: 'Q', answer_excerpt: 'A', heading_path: 'X › Y', created_at: '2026-10-02T00:00:00Z' });
    expect(feedbackDetails({ counts: 'x', samples: null })).toEqual({ wrong: 0, outdated: 0, samples: [] });
  });

  it('reads the review due date', () => {
    expect(reviewDueDetails({ review_due_at: '2026-11-01T00:00:00Z', overdue: true })).toEqual({ reviewDueAt: '2026-11-01T00:00:00Z', overdue: true });
    expect(reviewDueDetails({ overdue: 'yes' })).toEqual({ reviewDueAt: null, overdue: false });
  });

  it('reads contradiction pairs from pairs, excerpts or a single report', () => {
    const report = { excerpt: 'Tagegeld 28 €', other_excerpt: 'Tagegeld 24 €', heading_path: ['Reise'], other_heading_path: 'Reise › Inland', facts: ['28 €'], other_facts: ['24 €', 5], similarity: 0.91 };
    const expected = [{ index: 0, excerpt: 'Tagegeld 28 €', other_excerpt: 'Tagegeld 24 €', heading_path: 'Reise', other_heading_path: 'Reise › Inland', facts: ['28 €'], other_facts: ['24 €', '5'], similarity: 0.91, conflicts: [] }];
    expect(contradictionDetails({ pairs: [report, { excerpt: '', other_excerpt: '' }] })).toEqual(expected);
    expect(contradictionDetails({ excerpts: [report] })).toEqual(expected);
    expect(contradictionDetails(report)).toEqual(expected);
    expect(contradictionDetails({})).toEqual([]);
  });

  it('keeps the stored pair index when skipping empty pairs', () => {
    const pairs = contradictionDetails({ pairs: [{ excerpt: '' }, { excerpt: 'A', other_excerpt: 'B' }] });
    expect(pairs.map(pair => pair.index)).toEqual([1]);
  });

  it('reads named conflicts and drops malformed ones', () => {
    const [pair] = contradictionDetails({ pairs: [{
      excerpt: 'Kündigungsfrist 3 Monate', other_excerpt: 'Kündigungsfrist 6 Wochen',
      conflicts: [
        { label: 'Kündigungsfrist', value: '3 Monate', other_value: '6 Wochen' },
        { label: '', value: 28, other_value: '24' },
        { label: 'x', value: '', other_value: 'y' },
        'junk',
      ],
    }] });
    expect(pair.conflicts).toEqual([
      { label: 'Kündigungsfrist', value: '3 Monate', other_value: '6 Wochen' },
      { label: null, value: '28', other_value: '24' },
    ]);
    const many = Array.from({ length: 12 }, (_, index) => ({ label: null, value: String(index), other_value: 'x' }));
    expect(contradictionDetails({ excerpt: 'a', conflicts: many })[0].conflicts).toHaveLength(10);
  });

  it('reads a stored AI check and ignores unknown verdicts', () => {
    expect(aiCheckDetails({ ai_check: {
      verdict: 'no_contradiction', summary: ' Verschiedene Themen. ', checked_at: '2026-12-01T10:00:00Z', pairs_digest: 'abc',
      pairs: [{ index: 0, verdict: 'no_contradiction', explanation: 'Andere Frist' }, { index: 'x', verdict: 'unclear' }, { index: 1, verdict: 'maybe' }],
    } })).toEqual({
      verdict: 'no_contradiction', summary: 'Verschiedene Themen.', checked_at: '2026-12-01T10:00:00Z',
      pairs: [{ index: 0, verdict: 'no_contradiction', explanation: 'Andere Frist' }],
    });
    expect(aiCheckDetails({ ai_check: { verdict: 'maybe' } })).toBeNull();
    expect(aiCheckDetails({})).toBeNull();
  });
});

describe('highlightSegments', () => {
  it('marks values case-insensitively and keeps the rest as plain text', () => {
    expect(highlightSegments('Das Tagegeld beträgt 28 €.', ['28 €'])).toEqual([
      { text: 'Das Tagegeld beträgt ', mark: false }, { text: '28 €', mark: true }, { text: '.', mark: false },
    ]);
    expect(highlightSegments('Frist: DREI Monate', ['drei monate'])).toEqual([{ text: 'Frist: ', mark: false }, { text: 'DREI Monate', mark: true }]);
  });

  it('does not mark a number inside a longer number or an id', () => {
    const excerpt = 'Siehe [AWS](/jobs/7c4bed78-ff6a-43c5-80d4-6ab973b6f507) und Ziffer 43.';
    const segments = highlightSegments(excerpt, ['43', '80']);
    expect(segments.filter(segment => segment.mark).map(segment => segment.text)).toEqual(['43']);
    expect(segments.map(segment => segment.text).join('')).toBe(excerpt);
    expect(highlightSegments('im Jahr 2010', ['10'])).toEqual([{ text: 'im Jahr 2010', mark: false }]);
  });

  it('prefers the earlier and longer match on overlaps and handles empty input', () => {
    expect(highlightSegments('30 Tage', ['30', '30 Tage'])).toEqual([{ text: '30 Tage', mark: true }]);
    expect(highlightSegments('a <b>x</b>', ['<b>'])).toEqual([{ text: 'a ', mark: false }, { text: '<b>', mark: true }, { text: 'x</b>', mark: false }]);
    expect(highlightSegments('', ['x'])).toEqual([]);
    expect(highlightSegments('abc', [' ', ''])).toEqual([{ text: 'abc', mark: false }]);
  });
});
