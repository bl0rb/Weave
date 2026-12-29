// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import { useVisiblePolling } from '@/lib/data-cache';
import { EmbeddingChangeSection, IndexMaintenanceSection, RetrievalProviderTab } from './retrieval-provider-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));

vi.mock('@/lib/data-cache', () => ({ useVisiblePolling: vi.fn() }));

const json = vi.mocked(apiJson);

const config = {
  embedding_provider: 'fake', embedding_base_url: '', embedding_model: 'fake-embed', embedding_dimension: 1536,
  embedding_batch_size: 64, embedding_has_api_key: false, embedding_key_source: 'none', rerank_provider: 'none',
  rerank_base_url: '', rerank_model: '', rerank_max_documents: 50, rerank_batch_size: 16, rerank_threads: 4,
  rerank_has_api_key: false, rerank_key_source: 'none', semantic_weight: 0.5, lexical_weight: 0.5, updated_at: null,
};

const STATUS = '/api/v1/admin/retrieval-provider/reindex-status';
const MEMORY = '/api/v1/admin/knowledge-memory/status';
const REINDEX = '/api/v1/admin/retrieval-provider/reindex';
const run = (phase: string, extra: object = {}) => ({ phase, only_stale: false, model: 'neu', total: 4, processed: 4, failed: 0, ...extra });
const doneStatus = {
  total: 4, by_status: { indexed: 4 }, newest_updated_at: null, model: 'neu', documents_stale: 0,
  chunks_total: 10, chunks_current: 10, cards_total: 2, cards_current: 2, cards_stale_by_collection: {}, run: run('done'),
};
const memory = { mode: 'llm', collections_pending: 0, collections_building: 0, collections: [{ collection: 'raum', name: 'Vertrieb' }] };

function respond(overrides: Record<string, unknown> = {}) {
  json.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = init?.method && init.method !== 'GET' ? `${init.method} ${path}` : path;
    if (key in overrides) {
      const value = overrides[key];
      if (value instanceof Error) throw value;
      return typeof value === 'function' ? (value as (init?: RequestInit) => unknown)(init) : value;
    }
    if (path === '/api/v1/auth/admin/retrieval-provider' && !init?.method) return config;
    if (path === STATUS) return doneStatus;
    if (path === MEMORY) return memory;
    throw new Error(`unexpected request: ${key}`);
  });
}

beforeEach(() => {
  json.mockReset();
  vi.mocked(useVisiblePolling).mockClear();
  respond();
});

afterEach(cleanup);

it('renders the search/model config without the index maintenance section (moved to /admin/betrieb)', async () => {
  render(<RetrievalProviderTab />);
  expect(await screen.findByRole('heading', { name: 'Suche und Modelle' })).toBeTruthy();
  expect(screen.queryByRole('heading', { name: 'Index-Wartung' })).toBeNull();
});

it('renders the Index-Wartung section with the rebuild button and a link to the embedding change', async () => {
  render(<IndexMaintenanceSection />);
  expect(await screen.findByRole('heading', { name: 'Index-Wartung' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Vektoren neu berechnen/ })).toBeNull();
  expect(screen.getByRole('link', { name: 'Zum Embedding-Wechsel' }).getAttribute('href')).toBe('/admin/ki?bereich=suche-modelle');
  expect(screen.getByRole('button', { name: /Index aus Freigaben neu aufbauen/ })).toBeTruthy();
});

it('asks in a dialog before an embedding change and saves with confirm_reindex only then', async () => {
  const confirm = vi.spyOn(window, 'confirm');
  render(<RetrievalProviderTab />);
  fireEvent.change(await screen.findByLabelText('Embedding-Modell'), { target: { value: 'neues-modell' } });
  expect((screen.getByLabelText(/^Dimension/) as HTMLInputElement).disabled).toBe(true);
  respond({ 'PUT /api/v1/auth/admin/retrieval-provider': (init?: RequestInit) => ({ ...config, ...JSON.parse(String(init?.body)), reindex_started: true }) });
  fireEvent.click(screen.getByRole('button', { name: /Speichern/ }));

  expect(await screen.findByText(/Bis sie fertig ist, findet die Suche/)).toBeTruthy();
  expect(confirm).not.toHaveBeenCalled();
  expect(json.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PUT')).toBe(false);

  fireEvent.click(screen.getByRole('button', { name: 'Speichern und neu berechnen' }));
  await waitFor(() => expect(json).toHaveBeenCalledWith('/api/v1/auth/admin/retrieval-provider', expect.objectContaining({ method: 'PUT' })));
  const put = json.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === 'PUT');
  expect(JSON.parse(String((put?.[1] as RequestInit).body))).toMatchObject({ embedding_model: 'neues-modell', confirm_reindex: true });
  expect(await screen.findByText(/Die Neuberechnung läuft/)).toBeTruthy();
  confirm.mockRestore();
});

it('reports a saved model whose re-embedding could not start', async () => {
  render(<RetrievalProviderTab />);
  fireEvent.change(await screen.findByLabelText('Embedding-Modell'), { target: { value: 'neues-modell' } });
  respond({ 'PUT /api/v1/auth/admin/retrieval-provider': { ...config, embedding_model: 'neues-modell', reindex_started: false, reindex_error: 'Gespeichert, aber die Neuberechnung konnte nicht gestartet werden.' } });
  fireEvent.click(screen.getByRole('button', { name: /Speichern/ }));
  fireEvent.click(await screen.findByRole('button', { name: 'Speichern und neu berechnen' }));
  expect(await screen.findByText('Gespeichert, aber die Neuberechnung konnte nicht gestartet werden.')).toBeTruthy();
  expect(screen.getByText('Suchkonfiguration gespeichert.')).toBeTruthy();
});

it('shows every step done once nothing is left on another model', async () => {
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeTruthy();
  expect(screen.getByText(/Aktives Modell: neu/)).toBeTruthy();
  expect(screen.getByRole('progressbar', { name: 'Textabschnitte mit aktuellem Modell' }).getAttribute('aria-valuenow')).toBe('10');
  expect(screen.getByText(/kein Neuaufbau nötig/)).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Fehlende nachholen|Fehlgeschlagene erneut versuchen/ })).toBeNull();
  expect(vi.mocked(useVisiblePolling)).toHaveBeenLastCalledWith(expect.any(Function), null);
});

it('polls the memory only once the vectors are done', async () => {
  respond({ [STATUS]: { ...doneStatus, documents_stale: 3, chunks_current: 4, run: run('running', { processed: 1 }) } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Läuft: 1 von 4 Dokumenten/)).toBeTruthy();
  json.mockClear();
  const [poll] = vi.mocked(useVisiblePolling).mock.lastCall!;
  poll();
  await waitFor(() => expect(json).toHaveBeenCalledWith(STATUS));
  expect(json.mock.calls.some(([path]) => path === MEMORY)).toBe(false);
});

it('polls and locks the buttons while a run is in progress', async () => {
  respond({ [STATUS]: { ...doneStatus, documents_stale: 3, chunks_current: 4, run: run('running', { processed: 1 }) } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Läuft: 1 von 4 Dokumenten/)).toBeTruthy();
  expect((screen.getByRole('button', { name: 'Alles neu berechnen' }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
  expect(vi.mocked(useVisiblePolling)).toHaveBeenLastCalledWith(expect.any(Function), 10_000);
});

it('retries only the failed documents and cards after a run', async () => {
  respond({ [STATUS]: {
    ...doneStatus, documents_stale: 2, chunks_current: 9, cards_current: 1, cards_stale_by_collection: { raum: 1 },
    run: run('done', { failed: 2 }),
  }, [`POST ${REINDEX}`]: { started: true, task_id: 't' } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/2 Dokumente sind noch nicht auf dem aktuellen Modell/)).toBeTruthy();
  expect(screen.getByText(/Wissenskarten noch ohne aktuelle Vektoren: Vertrieb \(1\)/)).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'Fehlgeschlagene erneut versuchen' }));
  await waitFor(() => expect(json).toHaveBeenCalledWith(REINDEX, expect.objectContaining({ method: 'POST', body: JSON.stringify({ only_stale: true }) })));
  expect(await screen.findByText('Neuberechnung gestartet.')).toBeTruthy();
});

it('shows the conflict when a run is already in progress elsewhere', async () => {
  respond({ [STATUS]: { ...doneStatus, documents_stale: 1, run: run('idle') }, [`POST ${REINDEX}`]: new Error('Eine Neuberechnung der Vektoren läuft bereits.') });
  render(<EmbeddingChangeSection />);
  fireEvent.click(await screen.findByRole('button', { name: 'Fehlende nachholen' }));
  expect(await screen.findByText('Eine Neuberechnung der Vektoren läuft bereits.')).toBeTruthy();
});

it('re-embeds everything only after the confirm dialog', async () => {
  respond({ [`POST ${REINDEX}`]: { started: true, task_id: 't' } });
  render(<EmbeddingChangeSection />);
  fireEvent.click(await screen.findByRole('button', { name: 'Alles neu berechnen' }));
  expect(json).not.toHaveBeenCalledWith(REINDEX, expect.anything());
  expect(screen.getByText(/Provider geändert hat/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Neu berechnen' }));
  await waitFor(() => expect(json).toHaveBeenCalledWith(REINDEX, expect.objectContaining({ body: JSON.stringify({ only_stale: false }) })));
});

it('points to the knowledge memory while it catches up', async () => {
  respond({ [MEMORY]: { ...memory, collections_pending: 1 } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/baut gerade 1 Bereich nach/)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Zum Wissensgedächtnis' }).getAttribute('href')).toBe('/admin/ki?bereich=wissensgedaechtnis');
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
  expect(vi.mocked(useVisiblePolling)).toHaveBeenLastCalledWith(expect.any(Function), 10_000);
});

it('ignores pending spaces while the knowledge memory is off', async () => {
  respond({ [MEMORY]: { ...memory, mode: 'off', collections_pending: 2 } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeTruthy();
  expect(screen.queryByText(/baut gerade/)).toBeNull();
  expect(vi.mocked(useVisiblePolling)).toHaveBeenLastCalledWith(expect.any(Function), null);
});

it('does not call it done while the memory state is unknown', async () => {
  respond({ [MEMORY]: new Error('Rate limit exceeded') });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Stand des Wissensgedächtnisses unbekannt: Rate limit exceeded/)).toBeTruthy();
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
});

it('retries failed documents even when every row carries the model name', async () => {
  respond({ [STATUS]: { ...doneStatus, run: run('done', { failed: 2 }) }, [`POST ${REINDEX}`]: { started: true } });
  render(<EmbeddingChangeSection />);
  fireEvent.click(await screen.findByRole('button', { name: 'Fehlgeschlagene erneut versuchen' }));
  await waitFor(() => expect(json).toHaveBeenCalledWith(REINDEX, expect.objectContaining({ body: JSON.stringify({ only_stale: true }) })));
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
});

it('asks for a full run after a provider change under the same model name', async () => {
  respond({ [STATUS]: { ...doneStatus, full_run_current: false }, [`POST ${REINDEX}`]: { started: true } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/Provider oder Endpoint wurden seit der letzten vollständigen Neuberechnung geändert/)).toBeTruthy();
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Neuberechnung starten' }));
  await waitFor(() => expect(json).toHaveBeenCalledWith(REINDEX, expect.objectContaining({ body: JSON.stringify({ only_stale: false }) })));
});

it('lets a new start supersede a run on a replaced model', async () => {
  respond({ [STATUS]: { ...doneStatus, documents_stale: 4, chunks_current: 0, run: run('running', { model: 'alt', processed: 2 }) } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/rechnet noch mit „alt“/)).toBeTruthy();
  expect((screen.getByRole('button', { name: 'Alles neu berechnen' }) as HTMLButtonElement).disabled).toBe(false);
});

it('shows why a run was aborted', async () => {
  respond({ [STATUS]: { ...doneStatus, run: run('done', { processed: 0, total: 0, error: 'ValueError: unknown provider' }) } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText('Abgebrochen: ValueError: unknown provider')).toBeTruthy();
  expect(screen.queryByText(/Vektorsuche nutzt wieder alle Inhalte/)).toBeNull();
});

it('falls back gracefully for a knowledge service without counts', async () => {
  respond({ [STATUS]: { total: 4, by_status: { indexed: 4 }, newest_updated_at: null } });
  render(<EmbeddingChangeSection />);
  expect(await screen.findByText(/liefert keinen Fortschritt/)).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Alles neu berechnen' })).toBeTruthy();
});

it('starts a rebuild only after the confirm dialog is accepted and shows the requeued count', async () => {
  render(<IndexMaintenanceSection />);
  const trigger = await screen.findByRole('button', { name: 'Index aus Freigaben neu aufbauen' });
  fireEvent.click(trigger);

  expect(await screen.findByText(/nicht zurückgezogenen Freigaben erneut zur Auslieferung/)).toBeTruthy();

  respond({ 'POST /api/v1/admin/knowledge/rebuild': { requeued: 7, worker_required: true } });

  fireEvent.click(screen.getByRole('button', { name: 'Neu aufbauen' }));

  await waitFor(() => expect(json).toHaveBeenCalledWith('/api/v1/admin/knowledge/rebuild', { method: 'POST' }));
  expect(await screen.findByText(/7 Veröffentlichungen zur Neuauslieferung eingereiht\./)).toBeTruthy();
});

it('saves the central hit-count defaults and sends null for an emptied field', async () => {
  render(<RetrievalProviderTab />);
  const topK = await screen.findByLabelText('Kandidaten (top_k)');
  const finalK = screen.getByLabelText('Treffer (final_k)');
  fireEvent.change(topK, { target: { value: '30' } });
  fireEvent.change(finalK, { target: { value: '8' } });
  respond({ 'PUT /api/v1/auth/admin/retrieval-provider': (init?: RequestInit) => ({ ...config, ...JSON.parse(String(init?.body)) }) });
  fireEvent.click(screen.getByRole('button', { name: /Speichern/ }));
  await waitFor(() => expect(json).toHaveBeenCalledWith('/api/v1/auth/admin/retrieval-provider', expect.objectContaining({ method: 'PUT' })));
  const put = json.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === 'PUT');
  expect(JSON.parse(String((put?.[1] as RequestInit).body))).toMatchObject({ search_top_k: 30, search_final_k: 8 });

  fireEvent.change(topK, { target: { value: '' } });
  expect((topK as HTMLInputElement).value).toBe('');
  fireEvent.change(finalK, { target: { value: '500' } });
  expect((finalK as HTMLInputElement).value).toBe('200');
  fireEvent.change(finalK, { target: { value: '0' } });
  expect((finalK as HTMLInputElement).value).toBe('1');
  // final_k without top_k would be cut to Retrieval's hidden env top_k -> blocked.
  expect(screen.getByText('Bitte auch die Kandidatenzahl (top_k) setzen.')).toBeTruthy();
  expect((screen.getByRole('button', { name: /Speichern/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(finalK, { target: { value: '' } });
  json.mockClear();
  fireEvent.click(screen.getByRole('button', { name: /Speichern/ }));
  await waitFor(() => expect(json).toHaveBeenCalledWith('/api/v1/auth/admin/retrieval-provider', expect.objectContaining({ method: 'PUT' })));
  const second = json.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === 'PUT');
  expect(JSON.parse(String((second?.[1] as RequestInit).body))).toMatchObject({ search_top_k: null, search_final_k: null });
});

it('blocks saving with a localized error when final_k exceeds top_k', async () => {
  render(<RetrievalProviderTab />);
  const topK = await screen.findByLabelText('Kandidaten (top_k)');
  const finalK = screen.getByLabelText('Treffer (final_k)');
  fireEvent.change(topK, { target: { value: '5' } });
  fireEvent.change(finalK, { target: { value: '10' } });
  expect(screen.getByText('Darf nicht größer als die Kandidatenzahl (top_k) sein.')).toBeTruthy();
  const saveButton = screen.getByRole('button', { name: /Speichern/ }) as HTMLButtonElement;
  expect(saveButton.disabled).toBe(true);
  fireEvent.click(saveButton);
  expect(json.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === 'PUT')).toBe(false);
  fireEvent.change(topK, { target: { value: '30' } });
  expect(screen.queryByText('Darf nicht größer als die Kandidatenzahl (top_k) sein.')).toBeNull();
  expect(saveButton.disabled).toBe(false);
});

it('warns without blocking when top_k exceeds the reranker candidate limit', async () => {
  respond({ '/api/v1/auth/admin/retrieval-provider': { ...config, rerank_provider: 'api', rerank_max_documents: 50 } });
  render(<RetrievalProviderTab />);
  const topK = await screen.findByLabelText('Kandidaten (top_k)');
  const warning = /maximalen Kandidatenzahl des Rerankers \(50\)/;
  fireEvent.change(topK, { target: { value: '50' } });
  expect(screen.queryByText(warning)).toBeNull();
  fireEvent.change(topK, { target: { value: '100' } });
  expect(screen.getByText(warning)).toBeTruthy();
  expect((screen.getByRole('button', { name: /Speichern/ }) as HTMLButtonElement).disabled).toBe(false);
});

it('asks for a stored key again when it can no longer be read', async () => {
  respond({ '/api/v1/auth/admin/retrieval-provider': { ...config, embedding_key_source: 'unreadable' } });
  render(<RetrievalProviderTab />);
  expect(await screen.findAllByText(/API-Key ist nicht mehr lesbar/)).toHaveLength(1);
});
