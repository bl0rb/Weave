// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { ReviewDocument, ReviewInbox, resetReviewQueueCache } from './reviews';
import { useVisiblePolling } from '@/lib/data-cache';

const auth = vi.hoisted(() => ({ user: { role: 'admin' } as { role: 'admin' | 'user'; advanced_options_enabled?: boolean } }));
const push = vi.fn();
const refresh = vi.fn();
const replace = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push, refresh, replace }), usePathname: () => '/reviews' }));
vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiFetch: vi.fn(), apiJson: vi.fn() }));
vi.mock('@/lib/data-cache', () => ({ useVisiblePolling: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
vi.mock('@/components/back-link', () => ({ BackLink: ({ fallbackLabel }: { fallbackLabel: string }) => <span>{fallbackLabel}</span> }));
vi.mock('./technical-details', () => ({ TechnicalDetailsButton: ({ extraActions }: { extraActions?: React.ReactNode }) => <div><button>Technische Informationen</button>{extraActions}</div> }));
vi.mock('@/components/markdown/markdown-view', () => ({ MarkdownView: ({ markdown }: { markdown: string }) => <div>{markdown}</div> }));
const content = { id: 'doc', original_filename: 'Regelwerk.pdf', status: 'FINISHED', collection_id: 'area', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, can_reprocess: true, profile_id: 'ppocrv6_tiny_structurev3', release: null, review_decision: null, source: { kind: 'upload' as const, label: 'Hochgeladen', path: 'Kunden/Vertraege', url: null }, markdown: 'Geprüfter Text', markdown_sha256: 'a'.repeat(64),
  quality: { grade: 'A', score: 0.95, recommendation: 'allow', thresholds: { A: 0.9, B: 0.75 }, signals: { ocr_confidence: 0.92, confidence_sample_size: 1234, structure_quality: 0.8, noise_penalty: 0.05, text_quality: 0.95, field_validation: {} }, issues: [] },
  quality_missing_reason: null };
const capabilities = { profiles: [
  { value: 'ppocrv6_tiny_structurev3', label: 'Tiny', description: '', kind: 'ocr' },
  { value: 'ppocrv6_medium_structurev3', label: 'Medium', description: '', kind: 'ocr' },
  { value: 'vl:vision', label: 'VL: Dokumenten-KI', description: 'Vision model', kind: 'vl' },
  { value: 'openai_vision', label: 'Unconfigured vision', description: '', kind: 'vl' },
] };
const api = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);
const config = { publication_configured: true, team_name: 'Service', team_names: ['Service'] };
function mockDocument(overrides = {}) {
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path === '/api/v1/paddle/capabilities' ? capabilities : { ...content, ...overrides });
}
beforeEach(() => {
  resetReviewQueueCache();
  api.mockReset();
  fetcher.mockReset();
  fetcher.mockResolvedValue({ ok: true, blob: async () => new Blob(['{}'], { type: 'application/json' }) } as Response);
  push.mockReset();
  replace.mockReset();
  refresh.mockReset();
  vi.mocked(useVisiblePolling).mockClear();
  mockDocument();
});
afterEach(cleanup);
it('requires explicit confirmation and submits exactly the preview hash', async () => {
  render(<ReviewDocument id="doc" />);
  const button = await screen.findByRole('button', { name: 'Geprüften Stand freigeben' });
  expect((button as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole('checkbox', { name: /für die Berechtigten des Wissensbereichs/ })).toBeTruthy();
  expect(screen.queryByText(/Eine erfolgreiche Übergabe ist noch keine Bestätigung/)).toBeNull();
  expect(screen.getByText('Herkunft')).toBeTruthy();
  expect(screen.getByText('Hochgeladen: Kunden/Vertraege')).toBeTruthy();
  fireEvent.click(screen.getByRole('checkbox'));
  expect((button as HTMLButtonElement).disabled).toBe(false);
  api.mockResolvedValueOnce({ id: 'release', created_at: content.created_at, status: 'pending', error_message: null, released_by: 'anna' });
  fireEvent.click(button);
  await screen.findByText('Freigabe gespeichert');
  expect(screen.getByText('Freigegeben von anna')).toBeTruthy();
  const mutation = api.mock.calls.find(([path]) => path.endsWith('/release'));
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual({ markdown_sha256: content.markdown_sha256 });
});

it('shows who uploaded and last edited the document', async () => {
  mockDocument({ source: { ...content.source, uploaded_by: 'ada', uploaded_at: '2026-09-01T12:00:00Z', edited_by: 'bo', edited_at: '2026-09-20T08:00:00Z' } });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByText(/^Hochgeladen von ada am /)).toBeTruthy();
  expect(screen.getByText(/^Bearbeitet von bo am /)).toBeTruthy();
});

it('edits the markdown and releases it; a released document continues on its new version', async () => {
  mockDocument({ can_edit: true, release: { id: 'r1', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bearbeiten' }));
  const save = screen.getByRole('button', { name: 'Speichern & freigeben' });
  expect((save as HTMLButtonElement).disabled).toBe(true);  // nothing changed yet
  expect(screen.getByText(/bis ein geändertes Dokument – ein neuer Upload oder Sync – freigegeben wird/)).toBeTruthy();
  fireEvent.change(screen.getByRole('textbox', { name: 'Markdown-Inhalt' }), { target: { value: 'Korrigierter Text' } });

  api.mockRejectedValueOnce(new ApiError(409, 'Explicit confirmation of quality grade C is required'));
  fireEvent.click(save);
  const gradeC = await screen.findByRole('checkbox', { name: /nur Qualitätsstufe C/ });
  expect((save as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(gradeC);
  api.mockResolvedValueOnce({ document_id: 'doc-v2', document_version: 2, release: { id: 'r2', created_at: content.created_at, status: 'pending', error_message: null, released_by: 'anna' } });
  fireEvent.click(save);
  await waitFor(() => expect(push).toHaveBeenCalledWith('/reviews/doc-v2'));
  const [, init] = api.mock.calls.filter(([path]) => path === '/api/v1/portal/documents/doc/edit').at(-1)!;
  expect(JSON.parse(init?.body as string)).toEqual({ markdown: 'Korrigierter Text', markdown_sha256: content.markdown_sha256, accept_quality_warning: true });
});

it('offers no editor without the right to edit', async () => {
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Herkunft');
  expect(screen.queryByRole('button', { name: 'Bearbeiten' })).toBeNull();
});

it('deletes an unreleased document only after danger confirmation', async () => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Dokument löschen' }));
  expect(fetcher).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: 'Dokument löschen' }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v1/jobs/doc', { method: 'DELETE' }));
  expect(replace).toHaveBeenCalledWith('/reviews');
  expect(push).not.toHaveBeenCalled();
});
it('explains the quality grade with its signals and thresholds', async () => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByText('Warum Stufe A?'));
  expect(screen.getByText(/OCR-Konfidenz: 92 % \(Stichprobe: 1\.234 Werte\)/)).toBeTruthy();
  expect(screen.getByText(/Strukturqualität: 80 %/)).toBeTruthy();
  expect(screen.getByText(/Textqualität: 95 % \(Rauschen 5 %\)/)).toBeTruthy();
  expect(screen.getByText(/Schwellenwerte: A ab 90 %, B ab 75 %, sonst C\./)).toBeTruthy();
  expect(screen.getByText(/Gesamtwert: 95 %/)).toBeTruthy();
});

it('shows the missing-grade reason when no automatic quality check ran', async () => {
  mockDocument({ quality_grade: null, quality: null, quality_missing_reason: 'import_without_gate' });
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByText('Warum keine Bewertung?'));
  expect(screen.getByText(/Keine automatische Bewertung – Confluence-Importe/)).toBeTruthy();
});

it('permits explicitly confirmed grade C without rewriting its quality', async () => {
  mockDocument({ quality_grade: 'C', quality_recommendation: 'block', can_release: true });
  render(<ReviewDocument id="doc" />);
  const checkbox = await screen.findByRole('checkbox', { name: /trotz Qualitätsstufe C/ });
  const button = screen.getByRole('button', { name: 'Geprüften Stand freigeben' });
  expect((button as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(checkbox);
  api.mockResolvedValueOnce({ id: 'release', created_at: content.created_at, status: 'pending' });
  fireEvent.click(button);
  await screen.findByText('Freigabe gespeichert');
  const mutation = api.mock.calls.find(([path]) => path.endsWith('/release'));
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual({ markdown_sha256: content.markdown_sha256, accept_quality_warning: true });
});

it('skips a document and shows it as übersprungen with an unskip button', async () => {
  render(<ReviewDocument id="doc" />);
  const skipButton = await screen.findByRole('button', { name: 'Nicht freigeben' });
  api.mockResolvedValueOnce({ ...content, review_decision: 'skipped' });
  fireEvent.click(skipButton);
  await screen.findByRole('button', { name: 'Wieder zur Prüfung' });
  expect(screen.getByText('Übersprungen')).toBeTruthy();
  expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/documents/doc/skip')).toBe(true);
});

it('does not offer approval to a reader', async () => {
  mockDocument({ can_release: false, can_reprocess: false });
  render(<ReviewDocument id="doc" />);
  const box = await screen.findByRole('checkbox');
  expect((box as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByRole('button', { name: 'Geprüften Stand freigeben' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByRole('button', { name: 'Erneut verarbeiten' })).toBeNull();
  expect(screen.queryByRole('link', { name: 'Profile vergleichen' })).toBeNull();
});
it('offers the profile comparison next to reprocessing only with can_benchmark', async () => {
  mockDocument({ can_benchmark: true });
  render(<ReviewDocument id="doc" />);
  const link = await screen.findByRole('link', { name: 'Profile vergleichen' });
  expect(link.getAttribute('href')).toBe('/reviews/doc/benchmark');
  cleanup();
  mockDocument({ can_benchmark: false });
  render(<ReviewDocument id="doc" />);
  await screen.findByRole('button', { name: 'Erneut verarbeiten' });
  expect(screen.queryByRole('link', { name: 'Profile vergleichen' })).toBeNull();
});
it('requires another review after a stale-hash conflict', async () => {
  render(<ReviewDocument id="doc" />);
  await screen.findByRole('checkbox');
  fireEvent.click(screen.getByRole('checkbox'));
  api.mockRejectedValueOnce(new ApiError(409, 'stale hash'));
  fireEvent.click(screen.getByRole('button', { name: 'Geprüften Stand freigeben' }));
  await screen.findByRole('alert');
  await waitFor(() => expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false));
});

const pickProfile = (value: string) => fireEvent.click(screen.getAllByRole('radio').find(radio => (radio as HTMLInputElement).value === value)!);

it.each(['ppocrv6_medium_structurev3', 'vl:vision'])('reprocesses the reviewed hash with %s and removes the old approval UI', async profileId => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
  expect(screen.getByRole('radio', { name: /^Standard – schnell/ })).toBeTruthy();
  expect(screen.getByRole('radio', { name: /^Gründlich – komplexe Dokumente/ })).toBeTruthy();
  expect(screen.getByRole('radio', { name: /^Dokumenten-KI/ })).toBeTruthy();
  expect(screen.queryByRole('radio', { name: /Unconfigured vision/ })).toBeNull();
  expect(screen.getAllByRole('radio').some(radio => (radio as HTMLInputElement).checked)).toBe(false);
  expect((screen.getByRole('button', { name: 'Neu verarbeiten' }) as HTMLButtonElement).disabled).toBe(true);
  pickProfile(profileId);
  api.mockResolvedValueOnce({ job_id: 'doc', status: 'queued', profile_id: profileId });
  fireEvent.click(screen.getByRole('button', { name: 'Neu verarbeiten' }));
  const heading = await screen.findByRole('heading', { name: 'Erneute Verarbeitung gestartet' });
  await waitFor(() => expect(document.activeElement).toBe(heading));
  expect(screen.queryByText('Geprüfter Text')).toBeNull();
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(screen.getByRole('link', { name: 'Verarbeitung ansehen' }).getAttribute('href')).toBe('/documents?stand=processing');
  const calls = api.mock.calls.filter(([path]) => path.endsWith('/reprocess'));
  expect(calls).toHaveLength(1);
  expect(JSON.parse(calls[0][1]?.body as string)).toEqual({ profile_id: profileId, markdown_sha256: content.markdown_sha256 });
  expect(api.mock.calls.some(([path]) => path.endsWith('/release'))).toBe(false);
});

it('lists every server profile under Advanced only with the personal advanced options setting', async () => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
  expect(screen.queryByRole('heading', { name: 'Erweitert' })).toBeNull();
  cleanup();

  auth.user = { role: 'user', advanced_options_enabled: true };
  try {
    render(<ReviewDocument id="doc" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Erneut verarbeiten' }));
    await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
    // Curated choices keep their labels; the rest appear with server labels.
    expect(screen.getByRole('radio', { name: /^Standard – schnell/ })).toBeTruthy();
    expect(screen.getByRole('radio', { name: /^Dokumenten-KI/ })).toBeTruthy();
    const advanced = screen.getByRole('heading', { name: 'Erweitert' }).nextElementSibling!;
    expect(Array.from(advanced.querySelectorAll('strong')).map(label => label.textContent)).toEqual(['Unconfigured vision']);
    pickProfile('openai_vision');
    api.mockResolvedValueOnce({ job_id: 'doc', status: 'queued', profile_id: 'openai_vision' });
    fireEvent.click(screen.getByRole('button', { name: 'Neu verarbeiten' }));
    await screen.findByRole('heading', { name: 'Erneute Verarbeitung gestartet' });
    const calls = api.mock.calls.filter(([path]) => path.endsWith('/reprocess'));
    expect(JSON.parse(calls[0][1]?.body as string).profile_id).toBe('openai_vision');
  } finally {
    auth.user = { role: 'admin' };
  }
});

it('allows another profile for blocked quality without allowing approval', async () => {
  mockDocument({ can_release: false, quality_grade: 'C', quality_recommendation: 'block' });
  render(<ReviewDocument id="doc" />);
  await screen.findByRole('checkbox');
  expect((screen.getByRole('checkbox') as HTMLInputElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('clears the approval confirmation when the profile action is cancelled', async () => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('checkbox'));
  fireEvent.click(screen.getByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }));
  expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false);
  expect(api.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
});

it('keeps issued releases protected even if stale capabilities say reprocessing is possible', async () => {
  mockDocument({ release: { id: 'released', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Freigabe gespeichert');
  expect(screen.queryByRole('button', { name: 'Erneut verarbeiten' })).toBeNull();
});

it('offers indexing diagnostics to admins for released documents', async () => {
  mockDocument({ release: { id: 'released', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  const button = await screen.findByRole('button', { name: 'Indizierungsdiagnose herunterladen' });
  fireEvent.click(button);
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v1/portal/documents/doc/indexing-diagnostics'));
});

it('does not offer indexing diagnostics to regular users', async () => {
  auth.user = { role: 'user' };
  mockDocument({ release: { id: 'released', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Freigabe gespeichert');
  expect(screen.queryByRole('button', { name: 'Indizierungsdiagnose herunterladen' })).toBeNull();
  auth.user = { role: 'admin' };
});

it('shows a reprocessing conflict and does not claim the job was started', async () => {
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByRole('radiogroup', { name: 'Neues Verarbeitungsprofil' });
  pickProfile('ppocrv6_medium_structurev3');
  api.mockRejectedValueOnce(new ApiError(409, 'Preview changed'));
  fireEvent.click(screen.getByRole('button', { name: 'Neu verarbeiten' }));
  const alert = await screen.findByRole('alert');
  expect(alert.textContent).toContain('Bitte lade ihn erneut');
  expect(screen.queryByRole('heading', { name: 'Erneute Verarbeitung gestartet' })).toBeNull();
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('offers no invented profile when the server reports none', async () => {
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path === '/api/v1/paddle/capabilities' ? { profiles: [] } : content);
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Erneut verarbeiten' }));
  await screen.findByText(/kein passendes Profil verfügbar/);
  expect(screen.queryByRole('radio')).toBeNull();
  expect((screen.getByRole('button', { name: 'Neu verarbeiten' }) as HTMLButtonElement).disabled).toBe(true);
});


it('updates a released preview from indexing to ready without reloading its markdown', async () => {
  const release = { id: 'release', created_at: content.created_at, status: 'sent', error_message: null };
  let ready = false;
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path.startsWith('/api/v1/portal/indexing-status')
      ? { items: [{ job_id: 'doc', release, indexing: { state: ready ? 'indexed' : 'pending', indexed_at: ready ? '2026-09-02T11:31:12Z' : null, chunk_count: ready ? 2 : 0 } }] }
      : { ...content, release });
  render(<ReviewDocument id="doc" />);
  await screen.findByText(/freigegebenen Inhalte werden für die KI-Suche aufbereitet/);
  ready = true;
  act(() => vi.mocked(useVisiblePolling).mock.calls.at(-1)?.[0]());
  await screen.findByText('Indizierung abgeschlossen');
  expect(screen.getByText('Durchsuchbare Textabschnitte')).toBeTruthy();
  expect(screen.getByText('Geprüfter Text')).toBeTruthy();
  expect(api.mock.calls.filter(([path]) => path === '/api/v1/portal/documents/doc')).toHaveLength(1);
});

it.each([
  ['not_received', true], ['superseded', false],
] as const)('explains a failed delivery unless a newer release replaced it (%s)', async (state, shown) => {
  const release = { id: 'release', created_at: content.created_at, status: 'failed', error_message: 'Knowledge has withdrawn this version for good; delivering it again releases it as a new version' };
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path.startsWith('/api/v1/portal/indexing-status')
      ? { items: [{ job_id: 'doc', release, indexing: { state, indexed_at: null, chunk_count: 0 } }] }
      : { ...content, release: { ...release, error_message: null } });
  render(<ReviewDocument id="doc" />);
  await screen.findAllByText(shown ? /Grund: Der Wissensindex hat diesen Stand endgültig zurückgezogen/ : 'Durch neueren Stand ersetzt');
  expect(Boolean(screen.queryByText(/Die Übergabe ist fehlgeschlagen/))).toBe(shown);
  expect(Boolean(screen.queryByRole('button', { name: 'Übergabe erneut versuchen' }))).toBe(shown);
});

it('offers Neu indizieren for a released document and requeues it after confirmation', async () => {
  mockDocument({ release: { id: 'released', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Freigabe gespeichert');
  fireEvent.click(screen.getByRole('button', { name: 'Neu indizieren' }));
  api.mockResolvedValueOnce({ id: 'released', created_at: content.created_at, status: 'pending', error_message: null, released_by: 'anna' });
  fireEvent.click(await screen.findByRole('button', { name: 'Ja, neu indizieren' }));
  await waitFor(() => expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/documents/doc/reindex')).toBe(true));
  expect(screen.queryByRole('button', { name: 'Ja, neu indizieren' })).toBeNull();
});

it('hides Neu indizieren for a released document the caller cannot act on', async () => {
  mockDocument({ can_release: false, release: { id: 'released', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Freigabe gespeichert');
  expect(screen.queryByRole('button', { name: 'Neu indizieren' })).toBeNull();
});

it('highlights Neu indizieren as the primary action once the live index failed', async () => {
  const release = { id: 'release', created_at: content.created_at, status: 'sent', error_message: null };
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : typeof path === 'string' && path.startsWith('/api/v1/portal/indexing-status')
      ? { items: [{ job_id: 'doc', release, indexing: { state: 'failed', indexed_at: null, chunk_count: 0 } }] }
      : { ...content, release });
  render(<ReviewDocument id="doc" />);
  await screen.findByText('Die Indizierung ist fehlgeschlagen — mit „Neu indizieren“ erneut anstoßen.');
  const button = screen.getByRole('button', { name: 'Neu indizieren' });
  expect(button.className).not.toContain('border-emerald-200');
});

it('filters the review inbox by quality grade and resets pagination', async () => {
  const item = { id: 'd1', original_filename: 'Doc.pdf', status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };
  api.mockImplementation(async path => typeof path === 'string' && path.startsWith('/api/v1/portal/documents')
    ? { items: [item], total: 25 } : content);
  render(<ReviewInbox />);
  await screen.findByText('Doc.pdf');
  ['Alle', 'A', 'B', 'C', 'Ohne Bewertung'].forEach(label => expect(screen.getByRole('button', { name: label })).toBeTruthy());

  fireEvent.click(screen.getByRole('button', { name: 'Weiter' }));
  await waitFor(() => {
    const call = api.mock.calls.filter(([path]) => typeof path === 'string' && path.startsWith('/api/v1/portal/documents')).at(-1);
    expect(new URL(call?.[0] as string, 'http://localhost').searchParams.get('offset')).toBe('20');
  });

  fireEvent.click(screen.getByRole('button', { name: 'A' }));
  expect(screen.getByRole('button', { name: 'A' }).getAttribute('aria-pressed')).toBe('true');
  await waitFor(() => {
    const call = api.mock.calls.filter(([path]) => typeof path === 'string' && path.startsWith('/api/v1/portal/documents')).at(-1);
    const params = new URL(call?.[0] as string, 'http://localhost').searchParams;
    expect(params.get('quality_grade')).toBe('A');
    expect(params.get('offset')).toBe('0');
  });
});

it('offers the three review-state filters and requests review_state', async () => {
  const item = { id: 'd1', original_filename: 'Doc.pdf', status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };
  api.mockImplementation(async path => typeof path === 'string' && path.startsWith('/api/v1/portal/documents')
    ? { items: [item], total: 1 } : content);
  render(<ReviewInbox />);
  await screen.findByText('Doc.pdf');
  ['Zur Prüfung', 'Alle Dokumente', 'Übersprungen'].forEach(label => expect(screen.getByRole('button', { name: label })).toBeTruthy());

  fireEvent.click(screen.getByRole('button', { name: 'Übersprungen' }));
  await waitFor(() => {
    const call = api.mock.calls.filter(([path]) => typeof path === 'string' && path.startsWith('/api/v1/portal/documents')).at(-1);
    expect(new URL(call?.[0] as string, 'http://localhost').searchParams.get('review_state')).toBe('skipped');
  });
});

it('selects documents and releases them in bulk', async () => {
  const item = { id: 'd1', original_filename: 'Doc.pdf', status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };
  api.mockImplementation(async path => {
    if (typeof path === 'string' && path === '/api/v1/portal/documents/bulk') return { done: 1, errors: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [item], total: 1 };
    return content;
  });
  render(<ReviewInbox />);
  await screen.findByText('Doc.pdf');
  fireEvent.click(screen.getByRole('checkbox', { name: /Doc\.pdf auswählen/ }));
  expect(await screen.findByText('1 ausgewählt')).toBeTruthy();
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich habe die Inhalte geprüft/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigeben' }));
  await waitFor(() => expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/documents/bulk')).toBe(true));
  const call = api.mock.calls.find(([path]) => path === '/api/v1/portal/documents/bulk');
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({ job_ids: ['d1'], action: 'release', accept_quality_warnings: false, withdraw_released: false });
});

it('resets the bulk release confirmation after a batch so a new selection needs re-confirming', async () => {
  const item1 = { id: 'd1', original_filename: 'Doc1.pdf', status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };
  const item2 = { id: 'd2', original_filename: 'Doc2.pdf', status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } };
  api.mockImplementation(async path => {
    if (typeof path === 'string' && path === '/api/v1/portal/documents/bulk') return { done: 1, errors: [] };
    if (typeof path === 'string' && path.startsWith('/api/v1/portal/documents')) return { items: [item1, item2], total: 2 };
    return content;
  });
  render(<ReviewInbox />);
  await screen.findByText('Doc1.pdf');
  fireEvent.click(screen.getByRole('checkbox', { name: /Doc1\.pdf auswählen/ }));
  fireEvent.click(screen.getByRole('checkbox', { name: /Ich habe die Inhalte geprüft/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigeben' }));
  await waitFor(() => expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/documents/bulk')).toBe(true));
  await waitFor(() => expect(screen.queryByText('1 ausgewählt')).toBeNull());

  fireEvent.click(screen.getByRole('checkbox', { name: /Doc2\.pdf auswählen/ }));
  await screen.findByText('1 ausgewählt');
  const confirmCheckbox = screen.getByRole('checkbox', { name: /Ich habe die Inhalte geprüft/ }) as HTMLInputElement;
  expect(confirmCheckbox.checked).toBe(false);
  expect((screen.getByRole('button', { name: 'Freigeben' }) as HTMLButtonElement).disabled).toBe(true);
});

it('parks a document and offers to take it back into review', async () => {
  render(<ReviewDocument id="doc" />);
  const parkButton = await screen.findByRole('button', { name: 'Parken' });
  api.mockResolvedValueOnce({ ...content, review_decision: 'parked' });
  fireEvent.click(parkButton);
  await screen.findByRole('button', { name: 'Wieder zur Prüfung' });
  expect(screen.getByText('Geparkt')).toBeTruthy();
  expect(api.mock.calls.some(([path]) => path === '/api/v1/portal/documents/doc/park')).toBe(true);
});

it('pages through the open review queue like a ticket list', async () => {
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : typeof path === 'string' && path.startsWith('/api/v1/portal/documents?') ? { items: [{ id: 'first' }, { id: 'doc' }, { id: 'third' }], total: 250 }
      : { ...content });
  render(<ReviewDocument id="doc" />);
  // The total comes from the page, not from the (capped) list of fetched ids.
  expect(await screen.findByText('Dokument 2 von 250 zur Prüfung')).toBeTruthy();
  expect(screen.getByRole('link', { name: '← Vorheriges' }).getAttribute('href')).toBe('/reviews/first');
  expect(screen.getByRole('link', { name: 'Nächstes →' }).getAttribute('href')).toBe('/reviews/third');
});

it('reuses the fetched review queue when opening the next document, and loads artifacts without an auth redirect', async () => {
  const queueCalls = () => api.mock.calls.filter(([path]) => typeof path === 'string' && path.startsWith('/api/v1/portal/documents?')).length;
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : typeof path === 'string' && path.startsWith('/api/v1/portal/documents?') ? { items: [{ id: 'doc' }, { id: 'third' }], total: 2 }
      : { ...content });
  const { unmount } = render(<ReviewDocument id="doc" />);
  await screen.findByText('Dokument 1 von 2 zur Prüfung');
  const artifactsCall = api.mock.calls.find(([path]) => path === '/api/v1/jobs/doc/artifacts');
  expect(artifactsCall?.[1]).toMatchObject({ skipAuthRedirect: true });
  unmount();
  render(<ReviewDocument id="third" />);
  await screen.findByText('Dokument 2 von 2 zur Prüfung');
  expect(queueCalls()).toBe(1);
});

it('blocks park, skip and release while another decision is in flight', async () => {
  render(<ReviewDocument id="doc" />);
  const park = await screen.findByRole('button', { name: 'Parken' }) as HTMLButtonElement;
  fireEvent.click(screen.getByRole('checkbox'));
  const release = screen.getByRole('button', { name: 'Geprüften Stand freigeben' }) as HTMLButtonElement;
  api.mockImplementationOnce(() => new Promise(() => {}));
  fireEvent.click(park);
  await screen.findByRole('button', { name: 'Wird geparkt …' });
  expect(release.disabled).toBe(true);
  expect((screen.getByRole('button', { name: 'Nicht freigeben' }) as HTMLButtonElement).disabled).toBe(true);
});

const findingsQuality = { ...content.quality, findings: [
  { line: 3, column: 0, kind: 'gibberish' as const, text: 'xqzv kkrr' },
  { line: 9, column: 0, kind: 'repeated_line' as const, text: 'nirgends im Text' },
] };
it('toggles weak-spot highlighting and keeps unmatched findings listed', async () => {
  mockDocument({ markdown: 'Kopf\nxqzv kkrr hier\nEnde', quality: findingsQuality });
  render(<ReviewDocument id="doc" />);
  const toggle = await screen.findByRole('button', { name: /Schwachstellen markieren \(2\)/ });
  expect(toggle.getAttribute('aria-pressed')).toBe('false');
  expect(screen.getByText('2 Auffälligkeiten')).toBeTruthy();
  fireEvent.click(toggle);
  expect(toggle.getAttribute('aria-pressed')).toBe('true');
  expect(document.getElementById('finding-line-2')).toBeTruthy();
  expect(document.getElementById('finding-line-1')).toBeNull();
  expect(screen.getAllByText(/Nicht im Text zuordenbar/).length).toBeGreaterThan(0);
});
it('a finding in the release panel switches highlighting on', async () => {
  mockDocument({ markdown: 'Kopf\nxqzv kkrr hier', quality: findingsQuality });
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: /^Unleserlicher Text: xqzv kkrr/ }));
  expect(screen.getByRole('button', { name: /Schwachstellen markieren/ }).getAttribute('aria-pressed')).toBe('true');
});
it('shows the technical button in every state and puts diagnostics into it', async () => {
  mockDocument({ release: { id: 'r', created_at: content.created_at, status: 'pending', error_message: null, released_by: 'anna' } });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByRole('button', { name: 'Technische Informationen' })).toBeTruthy();
  expect(screen.getByRole('button', { name: /diagnose/i })).toBeTruthy();
  cleanup();
  mockDocument({ review_decision: 'skipped' });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByRole('button', { name: 'Technische Informationen' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /diagnose/i })).toBeNull();
});
it('requests the AI analysis only on click and renders the result', async () => {
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? { ...config, analysis_configured: true }
    : String(path).endsWith('/analysis') ? { markdown_sha256: 'x', generated_at: '2026-09-01T12:00:00Z', cached: true, summary: 'Alles lesbar.', recommendations: [{ severity: 'warning', action: 'check', title: 'Tabelle prüfen', detail: 'Zeile 4' }] } : { ...content });
  render(<ReviewDocument id="doc" />);
  const button = await screen.findByRole('button', { name: 'Handlungsempfehlung anfordern' });
  expect(api.mock.calls.some(([path]) => String(path).endsWith('/analysis'))).toBe(false);
  fireEvent.click(button);
  await screen.findByText('Alles lesbar.');
  expect(screen.getByText('Warnung')).toBeTruthy();
  expect(screen.getByText(/Prüfen: Tabelle prüfen/)).toBeTruthy();
  expect(screen.getByText(/Gespeichertes Ergebnis/)).toBeTruthy();
  const call = api.mock.calls.find(([path]) => String(path).endsWith('/analysis'));
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({ locale: 'de', refresh: false });
  fireEvent.click(screen.getByRole('button', { name: 'Neu analysieren' }));
  await waitFor(() => expect(api.mock.calls.filter(([path]) => String(path).endsWith('/analysis'))).toHaveLength(2));
});
it('disables the AI analysis with a reason when it is not configured', async () => {
  render(<ReviewDocument id="doc" />);
  const button = await screen.findByRole('button', { name: 'Handlungsempfehlung anfordern' });
  expect((button as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByText(/nicht eingerichtet/)).toBeTruthy();
});
it('shows a readable error when the analysis fails', async () => {
  api.mockImplementation(async path => { if (path === '/api/v1/portal/config') return { ...config, analysis_configured: true }; if (String(path).endsWith('/analysis')) throw new ApiError(502, 'analysis_failed'); return { ...content }; });
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Handlungsempfehlung anfordern' }));
  await screen.findByText(/Die Analyse ist fehlgeschlagen/);
});
it('opens the editor right away with initialEdit when the document is editable', async () => {
  mockDocument({ can_edit: true });
  render(<ReviewDocument id="doc" initialEdit />);
  await screen.findByRole('heading', { name: 'Markdown bearbeiten' });
});

it('shows „Prüfung & Aktualität“ with the comparison link on a released document', async () => {
  const versions = { items: [
    { job_id: 'doc', document_version: 2, content_sha256: null, status: 'FINISHED', created_at: content.created_at, uploaded_by: null, is_current: true },
    { job_id: 'doc-v1', document_version: 1, content_sha256: null, status: 'FINISHED', created_at: content.created_at, uploaded_by: null, is_current: false },
  ] };
  const released = { ...content, release: { id: 'r1', created_at: content.created_at, status: 'sent', error_message: null, released_by: 'anna' },
    review: { review_due_at: '2026-10-01T00:00:00Z', last_reviewed_at: '2026-04-01T00:00:00Z', last_reviewed_by: 'anna', overdue: true } };
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config : path === '/api/v1/jobs/doc/versions' ? versions : released);
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByRole('heading', { name: 'Prüfung & Aktualität' })).toBeTruthy();
  expect(screen.getByText('Überfällig')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Als geprüft bestätigen' })).toBeTruthy();
  expect((await screen.findByRole('link', { name: 'Versionen vergleichen' })).getAttribute('href')).toBe('/reviews/doc/changes?base=doc-v1');
});

it('shows who a document may be told to, also before its release, and lets only the owner change it', async () => {
  const classification = { classification: null, space_classification: 'internal', can_edit: true };
  mockDocument({ classification });
  const { unmount } = render(<ReviewDocument id="doc" />);
  expect(await screen.findByLabelText('Einstufung dieses Dokuments')).toBeTruthy();
  unmount();
  mockDocument({ classification: { ...classification, can_edit: false } });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByText('Vorgabe des Wissensbereichs')).toBeTruthy();
  expect(screen.queryByLabelText('Einstufung dieses Dokuments')).toBeNull();
});

it('shows the tags of the document with suggestions from its space, also before its release', async () => {
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path === '/api/v1/portal/collections/area/tags' ? { items: [{ name: 'preise', count: 2 }] }
      : { ...content, tags: { tags: ['vertrag'], can_edit: true } });
  const { container, unmount } = render(<ReviewDocument id="doc" />);
  expect(await screen.findByLabelText('Tag hinzufügen')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Tag „vertrag“ entfernen' })).toBeTruthy();
  await waitFor(() => expect((container.querySelector('datalist option') as HTMLOptionElement | null)?.value).toBe('preise'));
  unmount();
  mockDocument({ tags: { tags: ['vertrag'], can_edit: false } });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByText('vertrag')).toBeTruthy();
  expect(screen.queryByLabelText('Tag hinzufügen')).toBeNull();
});

it('releases with the snapshot hash that includes saved tags', async () => {
  // The tags are stamped into the snapshot: saving them changes markdown and hash (canonical_snapshot).
  let stored = { ...content, tags: { tags: ['vertrag'], can_edit: true } };
  api.mockImplementation(async (path, init) => {
    if (path === '/api/v1/portal/config') return config;
    if (path.endsWith('/collections/area/tags')) return { items: [] };
    if (init?.method === 'PUT') {
      const tags = [...JSON.parse(init.body as string).tags].sort();
      stored = { ...stored, markdown: `---\ntags: ${tags.join(', ')}\n---\nGeprüfter Text`, markdown_sha256: 'b'.repeat(64), tags: { tags, can_edit: true } };
      return stored.tags;
    }
    if (path.endsWith('/release')) return { id: 'release', created_at: content.created_at, status: 'pending', error_message: null, released_by: 'anna' };
    return stored;
  });
  render(<ReviewDocument id="doc" />);
  fireEvent.change(await screen.findByLabelText('Tag hinzufügen'), { target: { value: 'preise' } });
  fireEvent.click(screen.getByRole('button', { name: 'Tags speichern' }));
  expect(await screen.findByText(/^Tags gespeichert\./)).toBeTruthy();
  await screen.findByText(/tags: preise, vertrag/);
  fireEvent.click(screen.getByRole('checkbox', { name: /für die Berechtigten des Wissensbereichs/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Geprüften Stand freigeben' }));
  await screen.findByText('Freigabe gespeichert');
  const mutation = api.mock.calls.find(([path]) => path.endsWith('/release'));
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual({ markdown_sha256: 'b'.repeat(64) });
});

it('shows no review panel on an unreleased single-version document', async () => {
  render(<ReviewDocument id="doc" />);
  await screen.findByRole('button', { name: 'Geprüften Stand freigeben' });
  await waitFor(() => expect(api.mock.calls.some(([path]) => path === '/api/v1/jobs/doc/versions')).toBe(true));
  expect(screen.queryByRole('heading', { name: 'Prüfung & Aktualität' })).toBeNull();
  expect(screen.queryByRole('link', { name: 'Versionen vergleichen' })).toBeNull();
});

it('keeps the tags read-only while the markdown editor is open', async () => {
  // The editor carries the tags in its frontmatter: two places to change them at once could undo each other.
  api.mockImplementation(async path => path === '/api/v1/portal/config' ? config
    : path.endsWith('/collections/area/tags') ? { items: [] }
    : { ...content, can_edit: true, tags: { tags: ['vertrag'], can_edit: true } });
  render(<ReviewDocument id="doc" />);
  expect(await screen.findByLabelText('Tag hinzufügen')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Bearbeiten' }));
  await waitFor(() => expect(screen.queryByLabelText('Tag hinzufügen')).toBeNull());
  expect(screen.queryByRole('button', { name: 'Tags speichern' })).toBeNull();
  expect(screen.getAllByText('vertrag').length).toBeGreaterThan(0);
});

function mockTaggedDocument(beforeRefresh: () => Promise<void> = async () => undefined) {
  let stored = { ...content, can_edit: true, markdown: '---\ntags: vertrag\n---\nText', tags: { tags: ['vertrag'], can_edit: true } };
  let saved = false;
  api.mockImplementation(async (path, init) => {
    if (path === '/api/v1/portal/config') return config;
    if (path.endsWith('/collections/area/tags')) return { items: [] };
    if (path.endsWith('/edit')) return { document_id: 'doc', document_version: 1, release: null };
    if (init?.method === 'PUT') {
      const tags = [...JSON.parse(init.body as string).tags].sort();
      stored = { ...stored, markdown: `---\ntags: ${tags.join(', ')}\n---\nText`, markdown_sha256: 'b'.repeat(64), tags: { tags, can_edit: true } };
      saved = true;
      return stored.tags;
    }
    if (saved && path === '/api/v1/portal/documents/doc') await beforeRefresh();
    return stored;
  });
}

it('keeps saved tags when the editor is opened and cancelled', async () => {
  mockTaggedDocument();
  render(<ReviewDocument id="doc" />);
  fireEvent.change(await screen.findByLabelText('Tag hinzufügen'), { target: { value: 'preise' } });
  fireEvent.click(screen.getByRole('button', { name: 'Tags speichern' }));
  await screen.findByText(/^Tags gespeichert\./);
  fireEvent.click(screen.getByRole('button', { name: 'Bearbeiten' }));
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }));
  expect(screen.getByRole('button', { name: 'Tag „preise“ entfernen' })).toBeTruthy();
  fireEvent.change(screen.getByLabelText('Tag hinzufügen'), { target: { value: 'neu' } });
  fireEvent.click(screen.getByRole('button', { name: 'Tags speichern' }));
  await waitFor(() => expect(api.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(2));
  const last = api.mock.calls.filter(([, init]) => init?.method === 'PUT')[1];
  expect(JSON.parse(last[1]!.body as string).tags).toEqual(['preise', 'vertrag', 'neu']);
});

it('sends the hash of the text the editor was opened with', async () => {
  let refresh = () => {};
  mockTaggedDocument(() => new Promise(resolve => { refresh = resolve; }));
  render(<ReviewDocument id="doc" />);
  fireEvent.change(await screen.findByLabelText('Tag hinzufügen'), { target: { value: 'preise' } });
  fireEvent.click(screen.getByRole('button', { name: 'Tags speichern' }));
  await screen.findByText(/^Tags gespeichert\./);
  fireEvent.click(screen.getByRole('button', { name: 'Bearbeiten' }));
  const text = screen.getByLabelText('Markdown-Inhalt') as HTMLTextAreaElement;
  await act(async () => { refresh(); });
  fireEvent.change(text, { target: { value: `${text.value} neu` } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern & freigeben' }));
  await waitFor(() => expect(api.mock.calls.some(([path]) => path.endsWith('/edit'))).toBe(true));
  const edit = api.mock.calls.find(([path]) => path.endsWith('/edit'));
  expect(JSON.parse(edit![1]!.body as string).markdown_sha256).toBe(content.markdown_sha256);
});

it('shows the list of the current filter when an older answer arrives last', async () => {
  const item = (name: string) => ({ id: name, original_filename: name, status: 'FINISHED', collection_id: 'c1', collection_name: 'Service', created_at: '2026-09-01T12:00:00Z', quality_grade: 'A', quality_recommendation: 'allow', can_release: true, release: null, review_decision: null, source: { kind: 'upload', label: 'Hochgeladen', path: null, url: null } });
  const answers = new Map<string, (page: unknown) => void>();
  api.mockImplementation(path => new Promise(resolve => { answers.set(new URL(path, 'http://localhost').searchParams.get('review_state') ?? '', resolve); }));
  render(<ReviewInbox />);
  fireEvent.click(screen.getByRole('button', { name: 'Übersprungen' }));
  await waitFor(() => expect(answers.has('skipped')).toBe(true));
  await act(async () => { answers.get('skipped')!({ items: [item('Skipped.pdf')], total: 1 }); });
  await act(async () => { answers.get('review')!({ items: [item('Open.pdf')], total: 1 }); });
  expect(screen.getByText('Skipped.pdf')).toBeTruthy();
  expect(screen.queryByText('Open.pdf')).toBeNull();
});

it('keeps unsaved edits when a reload fails', async () => {
  mockDocument({ can_edit: true });
  render(<ReviewDocument id="doc" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Bearbeiten' }));
  fireEvent.change(screen.getByLabelText('Markdown-Inhalt'), { target: { value: 'Mein Entwurf' } });
  api.mockImplementation(async () => { throw new ApiError(502, 'Bad Gateway'); });
  fireEvent.click(screen.getByRole('button', { name: 'Stand neu laden' }));
  await screen.findByRole('alert');
  expect((screen.getByLabelText('Markdown-Inhalt') as HTMLTextAreaElement).value).toBe('Mein Entwurf');
});
