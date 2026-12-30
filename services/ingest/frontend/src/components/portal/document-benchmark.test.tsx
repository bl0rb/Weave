// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import type { BenchmarkRun } from '@/lib/portal-benchmark';
import { BENCHMARK_POLL_MS, DocumentBenchmark } from './document-benchmark';

const auth = vi.hoisted(() => ({ user: { role: 'user', advanced_options_enabled: false } }));
const push = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }), usePathname: () => '/reviews/doc/benchmark' }));
vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
vi.mock('@/components/back-link', () => ({ BackLink: ({ fallbackLabel }: { fallbackLabel: string }) => <span>{fallbackLabel}</span> }));

const api = vi.mocked(apiJson);
const sha = 'a'.repeat(64);
const preview = { id: 'doc', original_filename: 'Regelwerk.pdf', status: 'FINISHED', can_benchmark: true, markdown_sha256: sha, markdown: '# Alt' };
const capabilities = { profiles: [
  { value: 'ppocrv6_tiny', label: 'PP-OCRv6 tiny', description: 'tiny', kind: 'ocr' },
  { value: 'ppocrv6_tiny_structurev3', label: 'Tiny', description: '', kind: 'ocr' },
  { value: 'ppocrv6_medium_structurev3', label: 'Medium', description: '', kind: 'ocr' },
] };
const variant = (job_id: string, profile_id: string, label: string, status = 'FINISHED') => ({
  job_id, profile_id, label, kind: 'ocr' as const, status, error_message: status === 'FAILED' ? 'VL kaputt' : null,
  quality_grade: status === 'FINISHED' ? 'A' : null, duration_seconds: 4.2, page_count: 1, used_fallback: job_id === 'v2', output_chars: 10,
});
const completed: BenchmarkRun = {
  id: 'run', document_id: 'doc', status: 'completed', created_at: '2026-12-01T10:00:00Z', stale: false,
  adopted_job_id: null, adopted_at: null, adopted_by: null,
  variants: [
    variant('v1', 'ppocrv6_tiny_structurev3', 'Tiny'),
    variant('v2', 'ppocrv6_medium_structurev3', 'Medium'),
    variant('v3', 'ppocrv6_tiny', 'PP-OCRv6 tiny', 'FAILED'),
  ],
  sections: [
    { heading_path: ['Gleich'], differs: false, cells: [{ present: true, lines: ['Same'] }, { present: true, lines: ['Same'] }, { present: false, lines: [] }] },
    { heading_path: ['Tagegeld'], differs: true, cells: [{ present: true, lines: ['Inland: 24 Euro.', 'Gemeinsam.'] }, { present: true, lines: ['Inland: 28 Euro.', 'Gemeinsam.'] }, { present: false, lines: [] }] },
    { heading_path: ['Anhang'], differs: true, cells: [{ present: true, lines: ['Tabelle.'] }, { present: false, lines: [] }, { present: false, lines: [] }] },
  ],
};

function mockApi(run: BenchmarkRun | null | (() => BenchmarkRun | null), document: typeof preview = preview) {
  api.mockImplementation(async (path: string) => {
    if (path === '/api/v1/portal/documents/doc') return document;
    if (path === '/api/v1/portal/documents/doc/benchmark') return typeof run === 'function' ? run() : run;
    if (path === '/api/v1/paddle/capabilities') return capabilities;
    throw new Error(`unexpected ${path}`);
  });
}

beforeEach(() => { api.mockReset(); push.mockReset(); auth.user.advanced_options_enabled = false; });
afterEach(cleanup);

it('preselects three distinct profiles, filling up from the server list, and starts with the preview hash', async () => {
  mockApi(null);
  render(<DocumentBenchmark id="doc" />);
  await screen.findByRole('group', { name: 'Profile für den Vergleich (3 von 3)' });
  const boxes = () => screen.getAllByRole('checkbox') as HTMLInputElement[];
  // Only Standard and Gründlich are visible: the third comes from the remaining server profiles.
  expect(boxes().filter(box => box.checked).map(box => box.value)).toEqual(['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'ppocrv6_tiny']);
  expect(screen.getByRole('checkbox', { name: /^PP-OCRv6 tiny/ })).toBeTruthy();

  // With three chosen the other cards are locked; unchecking one frees a slot and blocks the start.
  expect(boxes().filter(box => !box.checked).every(box => box.disabled)).toBe(true);
  const third = boxes().find(box => box.value === 'ppocrv6_tiny')!;
  fireEvent.click(third);
  expect(screen.getByRole('group', { name: 'Profile für den Vergleich (2 von 3)' })).toBeTruthy();
  expect(boxes().some(box => box.disabled)).toBe(false);
  const start = screen.getByRole('button', { name: 'Vergleich starten' });
  expect((start as HTMLButtonElement).disabled).toBe(true);

  fireEvent.click(third);
  api.mockResolvedValueOnce({ ...completed, status: 'pending', sections: null, variants: completed.variants.map(item => ({ ...item, status: 'PENDING' })) });
  fireEvent.click(start);
  await screen.findByText('Die Profile verarbeiten das Dokument noch. Die Ansicht aktualisiert sich automatisch.');
  const call = api.mock.calls.find(([path, init]) => path === '/api/v1/portal/documents/doc/benchmark' && init?.method === 'POST');
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({
    profile_ids: ['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'ppocrv6_tiny'], markdown_sha256: sha,
  });
  expect(screen.queryByRole('button', { name: 'Diese Version übernehmen' })).toBeNull();
});

it('shows the results side by side with highlighted differences and missing-section placeholders', async () => {
  mockApi(completed);
  render(<DocumentBenchmark id="doc" />);
  const tagegeld = await screen.findByRole('region', { name: 'Tagegeld' });
  expect(tagegeld.className).toContain('portal-benchmark-differs');
  expect(within(tagegeld).getByText('Unterschiedlich')).toBeTruthy();
  // Only the differing lines are marked, the shared one is not.
  expect(within(tagegeld).getByText('Inland: 24 Euro.').tagName).toBe('MARK');
  expect(within(tagegeld).getAllByText('Gemeinsam.').every(line => line.tagName === 'SPAN')).toBe(true);
  const anhang = screen.getByRole('region', { name: 'Anhang' });
  expect(within(anhang).getByText('Abschnitt fehlt in diesem Ergebnis')).toBeTruthy();
  expect(within(anhang).getByText('Kein Ergebnis')).toBeTruthy();  // the failed variant
  const same = screen.getByRole('region', { name: 'Gleich' });
  expect(same.className).not.toContain('portal-benchmark-differs');
  // Header: curated names, grade, fallback badge, failure reason.
  expect(screen.getByRole('heading', { name: 'Standard – schnell' })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Gründlich – komplexe Dokumente' })).toBeTruthy();
  expect(screen.getByText('Ausweichverarbeitung')).toBeTruthy();
  expect(screen.getByText('VL kaputt')).toBeTruthy();
  expect(screen.getAllByRole('button', { name: 'Diese Version übernehmen' })).toHaveLength(2);

  fireEvent.click(screen.getByRole('checkbox', { name: 'Nur Unterschiede (2)' }));
  expect(screen.queryByRole('region', { name: 'Gleich' })).toBeNull();
  expect(screen.getByRole('region', { name: 'Tagegeld' })).toBeTruthy();
});

it('adopts the chosen version after confirmation and returns to the document', async () => {
  mockApi(completed);
  render(<DocumentBenchmark id="doc" />);
  const buttons = await screen.findAllByRole('button', { name: 'Diese Version übernehmen' });
  fireEvent.click(buttons[1]);
  await screen.findByRole('heading', { name: 'Version übernehmen?' });
  expect(screen.getByText(/Das Ergebnis von „Gründlich – komplexe Dokumente“ ersetzt/)).toBeTruthy();
  api.mockResolvedValueOnce({ ...completed, adopted_job_id: 'v2', adopted_at: '2026-12-01T11:00:00Z', sections: null });
  fireEvent.click(screen.getAllByRole('button', { name: 'Diese Version übernehmen' }).at(-1)!);
  await waitFor(() => expect(push).toHaveBeenCalledWith('/reviews/doc'));
  const call = api.mock.calls.find(([path]) => path === '/api/v1/portal/documents/doc/benchmark/adopt');
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({ variant_job_id: 'v2', markdown_sha256: sha });
});

it('shows a conflict when the document changed before adoption', async () => {
  mockApi(completed);
  render(<DocumentBenchmark id="doc" />);
  fireEvent.click((await screen.findAllByRole('button', { name: 'Diese Version übernehmen' }))[0]);
  await screen.findByRole('heading', { name: 'Version übernehmen?' });
  api.mockRejectedValueOnce(new ApiError(409, 'conflict'));
  fireEvent.click(screen.getAllByRole('button', { name: 'Diese Version übernehmen' }).at(-1)!);
  expect(await screen.findByText(/Die Version kann nicht übernommen werden/)).toBeTruthy();
  expect(push).not.toHaveBeenCalled();
});

it('offers no adoption for a stale comparison', async () => {
  mockApi({ ...completed, stale: true });
  render(<DocumentBenchmark id="doc" />);
  await screen.findByText(/Das Dokument wurde nach dem Start des Vergleichs geändert/);
  expect(screen.queryByRole('button', { name: 'Diese Version übernehmen' })).toBeNull();
});

it('shows other adoption errors localized instead of the backend text', async () => {
  mockApi(completed);
  render(<DocumentBenchmark id="doc" />);
  fireEvent.click((await screen.findAllByRole('button', { name: 'Diese Version übernehmen' }))[0]);
  await screen.findByRole('heading', { name: 'Version übernehmen?' });
  // E.g. someone else started a new comparison meanwhile, which deleted this one.
  api.mockRejectedValueOnce(new ApiError(404, 'Comparison result not found'));
  fireEvent.click(screen.getAllByRole('button', { name: 'Diese Version übernehmen' }).at(-1)!);
  expect(await screen.findByText(/Dieser Inhalt ist nicht verfügbar/)).toBeTruthy();
  expect(screen.queryByText('Comparison result not found')).toBeNull();
  expect(push).not.toHaveBeenCalled();
});

it('shows an open comparison read-only to someone who cannot reprocess the document', async () => {
  mockApi(completed, { ...preview, can_benchmark: false });
  render(<DocumentBenchmark id="doc" />);
  expect(await screen.findByRole('region', { name: 'Tagegeld' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Diese Version übernehmen' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'Neuen Vergleich starten' })).toBeNull();
  expect(screen.queryByRole('checkbox', { name: /^Standard – schnell/ })).toBeNull();
});

it('polls a running comparison until every variant is terminal', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    // Sections already while one variant runs; its cells are not present.
    const running: BenchmarkRun = {
      ...completed, status: 'running',
      variants: [completed.variants[0], { ...completed.variants[1], status: 'RUNNING', quality_grade: null }, completed.variants[2]],
      sections: completed.sections!.map(section => ({ ...section, cells: section.cells.map((cell, position) => (position === 1 ? { present: false, lines: [] } : cell)) })),
    };
    let current = running;
    mockApi(() => current);
    const polls = () => api.mock.calls.filter(([path]) => path === '/api/v1/portal/documents/doc/benchmark').length;
    render(<DocumentBenchmark id="doc" />);
    await screen.findByText(/Weitere Profile verarbeiten das Dokument noch/);
    expect(screen.getAllByText('Wird noch verarbeitet').length).toBeGreaterThan(0);
    expect(screen.getAllByRole('button', { name: 'Diese Version übernehmen' })).toHaveLength(1);
    expect(polls()).toBe(1);
    await act(async () => {});
    vi.advanceTimersByTime(BENCHMARK_POLL_MS);
    await waitFor(() => expect(polls()).toBe(2));
    current = completed;
    vi.advanceTimersByTime(BENCHMARK_POLL_MS);
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Diese Version übernehmen' })).toHaveLength(2));
    expect(polls()).toBe(3);
    // The interval ends in the effect cleanup after this render; let React run
    // its effects before the clock moves on (a loaded CI runner can lag here,
    // a browser never does within a 3 s tick).
    await act(async () => {});
    vi.advanceTimersByTime(BENCHMARK_POLL_MS * 3);
    expect(polls()).toBe(3);
  } finally {
    vi.useRealTimers();
  }
});

it('cancels a running variant from its own button', async () => {
  const running: BenchmarkRun = {
    ...completed, status: 'running',
    variants: [completed.variants[0], { ...completed.variants[1], status: 'RUNNING', quality_grade: null }, completed.variants[2]],
  };
  mockApi(running);
  render(<DocumentBenchmark id="doc" />);
  const cancel = await screen.findByRole('button', { name: 'Verarbeitung von „Gründlich – komplexe Dokumente“ abbrechen' });
  expect(screen.getAllByRole('button', { name: /^Verarbeitung von/ })).toHaveLength(1);
  api.mockResolvedValueOnce({
    ...completed, variants: [completed.variants[0], { ...completed.variants[1], status: 'FAILED', cancelled: true, error_message: 'Cancelled', quality_grade: null }, completed.variants[2]],
  });
  fireEvent.click(cancel);
  await screen.findByText('Abgebrochen');
  const call = api.mock.calls.find(([path]) => path === '/api/v1/portal/documents/doc/benchmark/variants/v2/cancel');
  expect(call?.[1]?.method).toBe('POST');
  expect(screen.queryByText('Cancelled')).toBeNull();
  expect(screen.queryByRole('button', { name: /^Verarbeitung von/ })).toBeNull();
});

it('never lets an older poll response undo a cancel', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    const running: BenchmarkRun = {
      ...completed, status: 'running',
      variants: [completed.variants[0], { ...completed.variants[1], status: 'RUNNING', quality_grade: null }, completed.variants[2]],
    };
    const cancelled: BenchmarkRun = {
      ...completed, variants: [completed.variants[0], { ...completed.variants[1], status: 'FAILED', cancelled: true, error_message: 'Cancelled', quality_grade: null }, completed.variants[2]],
    };
    let releasePoll: (run: BenchmarkRun) => void = () => {};
    let polls = 0;
    api.mockImplementation(async (path: string) => {
      if (path === '/api/v1/portal/documents/doc') return preview;
      if (path === '/api/v1/paddle/capabilities') return capabilities;
      if (path === '/api/v1/portal/documents/doc/benchmark/variants/v2/cancel') return cancelled;
      if (path === '/api/v1/portal/documents/doc/benchmark') {
        polls += 1;
        // The first load answers at once; the poll stays in flight.
        return polls === 1 ? running : new Promise<BenchmarkRun>(resolve => { releasePoll = resolve; });
      }
      throw new Error(`unexpected ${path}`);
    });
    render(<DocumentBenchmark id="doc" />);
    const cancel = await screen.findByRole('button', { name: /^Verarbeitung von/ });
    vi.advanceTimersByTime(BENCHMARK_POLL_MS);
    await waitFor(() => expect(polls).toBe(2));

    fireEvent.click(cancel);
    await screen.findByText('Abgebrochen');
    // The poll read the run before the cancel and answers only now.
    releasePoll(running);
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(screen.getByText('Abgebrochen')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Verarbeitung von/ })).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it('adopts a finished variant while others still run, with a warning', async () => {
  const running: BenchmarkRun = {
    ...completed, status: 'running',
    variants: [completed.variants[0], { ...completed.variants[1], status: 'RUNNING', quality_grade: null }, { ...completed.variants[2], status: 'PENDING', error_message: null }],
  };
  mockApi(running);
  render(<DocumentBenchmark id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Diese Version übernehmen' }));
  await screen.findByRole('heading', { name: 'Version übernehmen?' });
  expect(screen.getByText('Noch laufende Profile werden dabei abgebrochen und ihre Ergebnisse verworfen.')).toBeTruthy();
  api.mockResolvedValueOnce({ ...completed, adopted_job_id: 'v1', adopted_at: '2026-12-01T11:00:00Z', sections: null });
  fireEvent.click(screen.getAllByRole('button', { name: 'Diese Version übernehmen' }).at(-1)!);
  await waitFor(() => expect(push).toHaveBeenCalledWith('/reviews/doc'));
});

it('offers no cancel to someone who cannot reprocess the document', async () => {
  const running: BenchmarkRun = { ...completed, status: 'running', variants: [completed.variants[0], { ...completed.variants[1], status: 'RUNNING' }, completed.variants[2]] };
  mockApi(running, { ...preview, can_benchmark: false });
  render(<DocumentBenchmark id="doc" />);
  await screen.findByText(/Weitere Profile verarbeiten das Dokument noch/);
  expect(screen.queryByRole('button', { name: /^Verarbeitung von/ })).toBeNull();
});

it('explains a cancel that came too late and reloads the comparison', async () => {
  const running: BenchmarkRun = { ...completed, status: 'running', variants: [completed.variants[0], { ...completed.variants[1], status: 'PENDING' }, completed.variants[2]] };
  let current: BenchmarkRun = running;
  mockApi(() => current);
  render(<DocumentBenchmark id="doc" />);
  const cancel = await screen.findByRole('button', { name: /^Verarbeitung von/ });
  api.mockRejectedValueOnce(new ApiError(409, 'This result is no longer processing'));
  current = completed;
  fireEvent.click(cancel);
  expect(await screen.findByText(/Dieses Profil ist schon fertig/)).toBeTruthy();
  await waitFor(() => expect(screen.queryByRole('button', { name: /^Verarbeitung von/ })).toBeNull());
  expect(screen.queryByText('This result is no longer processing')).toBeNull();
});

it('shows no "still processing" once every variant ended without a result', async () => {
  const ended: BenchmarkRun = {
    ...completed, status: 'failed', sections: [],
    variants: completed.variants.map(item => ({ ...item, status: 'FAILED', cancelled: true, quality_grade: null })),
  };
  mockApi(ended);
  render(<DocumentBenchmark id="doc" />);
  expect((await screen.findAllByText('Abgebrochen')).length).toBe(3);
  expect(screen.queryByText(/verarbeiten das Dokument noch/)).toBeNull();
  expect(screen.queryByRole('button', { name: /^Verarbeitung von/ })).toBeNull();
});
