// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { admin as de } from '@/i18n/messages/de/admin';
import { ApiError, apiJson } from '@/lib/api';
import { GatesTab } from './gates-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));

const api = vi.mocked(apiJson);

const result = (gate_id: string, status: string, values: Record<string, unknown> = {}, rows: unknown[][] = [[]]) => ({
  gate_id, status, values, rows, measured_at: '2026-12-14T10:00:00+00:00', duration_ms: 42, detail: null,
});

const LIST = {
  statement_timeout_ms: 10000,
  gates: [
    { id: 'bulk_vs_bulk', group: 'queues', plan: ['P5-13'], kind: 'measured', section: 'Massen- gegen Massenstart',
      measurable: true, result: result('bulk_vs_bulk', 'triggered', { kleine_auftraege: 3, warten_p95_min: 41.25 },
        [[{ kleine_auftraege: 3, warten_p95_min: 41.25 }]]) },
    { id: 'queue_age', group: 'queues', plan: ['P5-08'], kind: 'sampler', section: 'Wartezeit IO- und knowledge-Queue',
      measurable: false, result: null },
    { id: 'fallback_share', group: 'ocr', plan: [], kind: 'measured', section: 'Fallback-Anteil', measurable: true,
      result: null },
    { id: 'losses', group: 'ocr', plan: [], kind: 'partial', section: 'Verluste nach Ursache', measurable: true,
      result: result('losses', 'attention', { ursachen: { heartbeat_stale: 2, drained: 1 } }) },
    { id: 'memory', group: 'memory', plan: ['P5-03'], kind: 'partial', section: 'Speicher und Laden je Profil',
      measurable: true, result: result('memory', 'insufficient', {
        fehlende_profile: ['ppocrv6_small', '*_structurev3'], mindestens_auftraege: 20 }) },
    { id: 'memory_slope', group: 'memory', plan: ['P5-05'], kind: 'staging', section: 'Speicherverlauf im Kindprozess',
      measurable: true, result: null },
    { id: 'embedding_errors', group: 'chat', plan: ['P5-09', 'P5-18'], kind: 'command',
      section: '`embedding_error` und `rerank_error`', measurable: false, result: null },
  ],
};

function serve(measured: Record<string, unknown | Error> = {}) {
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path === '/api/v1/admin/gates') return structuredClone(LIST);
    const match = /^\/api\/v1\/admin\/gates\/([a-z_]+)\/measure$/.exec(path);
    if (match && init?.method === 'POST') {
      const answer = measured[match[1]] ?? result(match[1], 'ok');
      if (answer instanceof Error) throw answer;
      return answer;
    }
    throw new Error(`unexpected ${path}`);
  });
}

const row = (name: RegExp | string) => screen.getByRole('rowheader', { name }).closest('tr')!;

beforeEach(() => {
  api.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it('groups the gates and shows verdict, values, plan and where the command is', async () => {
  serve();
  render(<GatesTab />);
  const queues = within((await screen.findByRole('heading', { name: 'Warteschlangen' })).closest('section')!);
  expect(screen.getAllByRole('heading', { level: 2 }).map(heading => heading.textContent)).toEqual([
    'Warteschlangen', 'OCR-Verarbeitung', 'Speicher und Modellladen', 'Chat und Suche']);
  const bulk = queues.getByRole('rowheader', { name: /Massen- gegen Massenstart/ }).closest('tr')!;
  expect(bulk.textContent).toContain('P5-13');
  expect(within(bulk).getByText('Änderung fällig')).toBeTruthy();
  expect(bulk.textContent).toContain('Kleine Aufträge: 3');
  expect(bulk.textContent).toContain('Wartezeit p95 (min): 41,25');

  expect(row(/Verluste nach Ursache/).textContent).toContain('Richtwert überschritten');
  expect(row(/Verluste nach Ursache/).textContent).toContain('heartbeat_stale: 2, drained: 1');
  expect(row(/Verluste nach Ursache/).textContent).toContain('Teilweise gemessen, Rest per Befehl');
  expect(row(/Speicher je Profil/).textContent).toContain('Fehlende Profile: ppocrv6_small, *_structurev3');
  expect(row(/Speicherverlauf im Kindprozess/).textContent).toContain('Gilt nur unter Staging-Bedingungen');
  expect(row(/Fallback-Anteil/).textContent).toContain('Noch nicht gemessen');

  // Not reachable from Weave-Ingest: no button, the paragraph with the command instead.
  const chat = row(/Embedding- und Rerank-Fehler/);
  expect(chat.textContent).toContain('Nur per Befehl');
  expect(chat.textContent).toContain('„embedding_error und rerank_error“ in docs/betrieb.md §13.1');
  expect(within(chat).queryByRole('button')).toBeNull();
  expect(screen.getByText(/Jede Abfrage endet nach 10 s/)).toBeTruthy();
});

it('measures one gate and shows the new verdict', async () => {
  serve({ fallback_share: result('fallback_share', 'attention', { pypdf_fallback_prozent: 1.6 }) });
  render(<GatesTab />);
  const fallback = await screen.findByRole('rowheader', { name: /Fallback-Anteil/ });
  fireEvent.click(within(fallback.closest('tr')!).getByRole('button', { name: 'Fallback-Anteil messen' }));
  await waitFor(() => expect(row(/Fallback-Anteil/).textContent).toContain('Richtwert überschritten'));
  expect(row(/Fallback-Anteil/).textContent).toContain('pypdf-Fallback (%): 1,6');
  expect(api).toHaveBeenCalledWith('/api/v1/admin/gates/fallback_share/measure', { method: 'POST' });
});

it('shows why a measurement gave no verdict', async () => {
  serve({ bulk_vs_bulk: { ...result('bulk_vs_bulk', 'timeout'), detail: 'statement timeout (10000 ms)' } });
  render(<GatesTab />);
  const bulk = await screen.findByRole('rowheader', { name: /Massen- gegen Massenstart/ });
  fireEvent.click(within(bulk.closest('tr')!).getByRole('button', { name: 'Massen- gegen Massenstart messen' }));
  await waitFor(() => expect(row(/Massen- gegen Massenstart/).textContent).toContain('Zeitlimit erreicht'));
  expect(row(/Massen- gegen Massenstart/).textContent).toContain('statement timeout (10000 ms)');
});

it('measures all measurable gates one after the other and stops at the rate limit', async () => {
  serve({ memory: new ApiError(429, 'Too many requests') });
  render(<GatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Alle messen' }));
  await waitFor(() => expect(screen.getByText(/Abgebrochen nach 3 von 5/)).toBeTruthy());
  const posted = api.mock.calls.filter(([, init]) => init?.method === 'POST').map(([path]) => path);
  expect(posted).toEqual([
    '/api/v1/admin/gates/bulk_vs_bulk/measure', '/api/v1/admin/gates/fallback_share/measure',
    '/api/v1/admin/gates/losses/measure', '/api/v1/admin/gates/memory/measure',
  ]);
  expect(screen.getByText(/Too many requests/)).toBeTruthy();
});

it('samples the age of the oldest message for P5-08 every 30 seconds', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  serve();
  // The third sample finds the queue empty (depth 0, no oldest message): 0 s.
  const ages = [10, 90, null, 30];
  let sample = 0;
  const gates = api.getMockImplementation()!;
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path !== '/api/v1/auth/admin/system-status?refresh=true') return gates(path, init);
    const age = ages[Math.min(sample++, ages.length - 1)];
    return { queues: [
      { service: 'ingest', name: 'weave.ingest.default', depth: age === null ? 0 : 2, oldest_age_seconds: age },
      { service: 'ingest', name: 'weave.ingest.ocr', depth: 9, oldest_age_seconds: 999 },
      { service: 'knowledge', name: 'weave.knowledge.index', depth: null, oldest_age_seconds: null },
    ] };
  });
  render(<GatesTab />);
  const sampler = (await screen.findByRole('rowheader', { name: /Wartezeit IO- und knowledge-Queue/ })).closest('tr')!;
  fireEvent.click(within(sampler).getByRole('button', { name: 'Stichproben starten' }));
  await act(async () => { await vi.advanceTimersByTimeAsync(3 * 30_000); });
  const text = row(/Wartezeit IO- und knowledge-Queue/).textContent!;
  // Four samples: 10, 90, empty (0), 30 s. An unreadable queue (depth null) gives none.
  expect(text).toContain('weave.ingest.default: 4 Proben, p95 90 s – über der Schwelle');
  expect(text).toContain('weave.knowledge.index: 0 Proben');
  expect(text).not.toContain('weave.ingest.ocr');
  expect(text).toContain('vorläufig');
  fireEvent.click(within(row(/Wartezeit IO- und knowledge-Queue/)).getByRole('button', { name: 'Stichproben beenden' }));
  const calls = api.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(5 * 30_000); });
  expect(api.mock.calls.length).toBe(calls);
});

it('has a label for every gate of the backend catalog', () => {
  const catalog = readFileSync(resolve(__dirname, '../../../../backend/app/services/gate_catalog.py'), 'utf8');
  const ids = [...catalog.matchAll(/^ {4}Gate\('([a-z0-9_]+)'/gm)].map(match => match[1]);
  // Every Gate( of the catalog tuple was found (the class definition aside).
  expect(ids.length).toBe([...catalog.matchAll(/\bGate\(/g)].length);
  expect(ids.length).toBe(25);
  const labels = de as Record<string, string>;
  for (const id of ids) expect(labels[`gates.gate.${id}`], id).toBeTruthy();
  for (const group of new Set([...catalog.matchAll(/^ {4}Gate\('[a-z0-9_]+', '([a-z]+)'/gm)].map(match => match[1]))) {
    expect(labels[`gates.group.${group}`], group).toBeTruthy();
  }
});

it('lists a loading error instead of an empty page', async () => {
  api.mockRejectedValue(new ApiError(500, 'boom'));
  render(<GatesTab />);
  expect(await screen.findByText(/boom/)).toBeTruthy();
});


function sampleWith(answer: (n: number) => unknown) {
  let n = 0;
  const gates = api.getMockImplementation()!;
  api.mockImplementation(async (path: string, init?: RequestInit) => {
    if (path !== '/api/v1/auth/admin/system-status?refresh=true') return gates(path, init);
    const value = answer(n++);
    if (value instanceof Error) throw value;
    return value;
  });
}

const queues = (ingest: number | null, knowledge: number | null = 0) => ({ queues: [
  { name: 'weave.ingest.default', depth: ingest === null ? null : 1, oldest_age_seconds: ingest },
  { name: 'weave.knowledge.index', depth: knowledge === null ? null : 1, oldest_age_seconds: knowledge },
] });

async function startSampler() {
  const sampler = (await screen.findByRole('rowheader', { name: /Wartezeit IO- und knowledge-Queue/ })).closest('tr')!;
  fireEvent.click(within(sampler).getByRole('button', { name: 'Stichproben starten' }));
}

it('ends the sampling after one hour and says when the run has gaps', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  serve();
  // 60 s exactly is not above the threshold; one request fails.
  sampleWith((n) => (n === 5 ? new ApiError(503, 'unavailable') : queues(60, 5)));
  render(<GatesTab />);
  await startSampler();
  await act(async () => { await vi.advanceTimersByTimeAsync(60 * 60_000); });
  const text = row(/Wartezeit IO- und knowledge-Queue/).textContent!;
  expect(text).toContain('weave.ingest.default: 120 Proben, p95 60 s – nicht über der Schwelle');
  expect(text).toContain('Lauf beendet, aber lückenhaft (fehlgeschlagene Abfragen: 1, Lücken über 45 s: 0)');
  expect(within(row(/Wartezeit IO- und knowledge-Queue/)).getByRole('button', { name: 'Stichproben starten' })).toBeTruthy();
  const calls = api.mock.calls.length;
  await act(async () => { await vi.advanceTimersByTimeAsync(10 * 30_000); });
  expect(api.mock.calls.length).toBe(calls);
});

it('says when the system status lists no queues (an older backend)', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  serve();
  sampleWith(() => ({ components: [] }));
  render(<GatesTab />);
  await startSampler();
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(row(/Wartezeit IO- und knowledge-Queue/).textContent).toContain('weave.ingest.default: fehlt im Systemstatus');
});

it('drops an answer that arrives after the run was restarted', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  serve();
  let release: (value: unknown) => void = () => {};
  sampleWith((n) => (n === 0 ? new Promise((resolve) => { release = resolve; }) : queues(500)));
  render(<GatesTab />);
  await startSampler();
  const sampler = () => row(/Wartezeit IO- und knowledge-Queue/);
  fireEvent.click(within(sampler()).getByRole('button', { name: 'Stichproben beenden' }));
  fireEvent.click(within(sampler()).getByRole('button', { name: 'Stichproben starten' }));
  await act(async () => { release(queues(10)); await vi.advanceTimersByTimeAsync(0); });
  // Only the new run's own answer (500 s) counts, not the old 10 s.
  await waitFor(() => expect(sampler().textContent).toContain('weave.ingest.default: 1 Probe, p95 500 s'));
});

it('keeps the last verdict when another measurement is running and ends "Alle messen"', async () => {
  serve({ bulk_vs_bulk: { ...result('bulk_vs_bulk', 'busy'), detail: 'another measurement is running' } });
  render(<GatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Alle messen' }));
  await waitFor(() => expect(screen.getByText(/Abgebrochen nach 0 von 5: Messung läuft schon/)).toBeTruthy());
  const bulk = row(/Massen- gegen Massenstart/);
  expect(bulk.textContent).toContain('Änderung fällig');
  expect(bulk.textContent).toContain('Kleine Aufträge: 3');
  expect(bulk.textContent).toContain('Messung läuft schon: another measurement is running');
  expect(api.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1);
});
