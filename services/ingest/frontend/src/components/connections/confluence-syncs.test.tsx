// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import type { ImportSync } from '@/lib/imports';
import { ConfluenceSyncs } from './confluence-syncs';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.mocked(apiJson).mockReset(); });

const sync = (overrides: Partial<ImportSync> = {}): ImportSync => ({
  id: 'sync-1', source_id: 'source-1', source_name: 'Confluence', scope_type: 'space', scope_value: 'DOC', root_page_title: 'Handbuch',
  collection_id: 'space-a', collection_name: 'Servicewissen', enabled: true, interval_seconds: 21600,
  last_success_at: '2026-10-17T08:00:00Z', last_error: null, next_refresh_at: '2999-01-01T00:00:00Z', created_at: '2026-10-01T00:00:00Z',
  last_run: { id: 'run-9', status: 'finished', is_refresh: true, created_at: '2026-10-17T07:50:00Z', finished_at: '2026-10-17T08:00:00Z', pages_imported: 4, pages_failed: 0 },
  options: { collection_id: 'space-a', max_pages: 10, max_depth: 2, include_attachments: true, ocr_attachments: false, ocr_profile_id: null, tags: [], email: '', path_tags: false, webhook_connection_id: null },
  ...overrides,
});

it('lists each configured import with target, schedule, last run and actions', () => {
  render(<ConfluenceSyncs sourceId="source-1" syncs={[sync(), sync({ id: 'sync-2', scope_value: 'HR', root_page_title: '', enabled: false, next_refresh_at: null, last_run: null, last_success_at: null, last_error: 'Seite nicht gefunden' })]} onChanged={async () => {}} />);
  expect(screen.getByText('Importe (2)')).toBeTruthy();
  expect(screen.getAllByText('Ziel: Servicewissen')).toHaveLength(2);
  expect(screen.getByText('Bereich HR')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Abgeschlossen' }).getAttribute('href')).toBe('/imports/run-9');
  expect(screen.getByRole('link', { name: 'Handbuch bearbeiten' }).getAttribute('href')).toBe('/imports/new?sync=sync-1');
  expect(screen.getByRole('link', { name: /Import hinzufügen/ }).getAttribute('href')).toBe('/imports/new?source=source-1');
  expect(screen.getByText('Seite nicht gefunden')).toBeTruthy();
});

it('toggles auto-sync and starts a run now', async () => {
  const api = vi.mocked(apiJson);
  api.mockImplementation(async (path) => (String(path).endsWith('/run') ? { id: 'run-new' } : sync({ enabled: false })));
  const onChanged = vi.fn(async () => {});
  render(<ConfluenceSyncs sourceId="source-1" syncs={[sync()]} onChanged={onChanged} />);
  fireEvent.click(screen.getByRole('switch', { name: 'Automatisch aktualisieren' }));
  await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
  expect(api).toHaveBeenCalledWith('/api/v1/import/syncs/sync-1', expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ enabled: false }) }));
  fireEvent.click(screen.getByRole('button', { name: 'Jetzt synchronisieren' }));
  expect((await screen.findByRole('link', { name: 'Lauf ansehen' })).getAttribute('href')).toBe('/imports/run-new');
  expect(api).toHaveBeenCalledWith('/api/v1/import/syncs/sync-1/run', { method: 'POST' });
});

it('switches a manual import on with the interval it shows', async () => {
  const api = vi.mocked(apiJson);
  api.mockResolvedValue(sync());
  render(<ConfluenceSyncs sourceId="source-1" syncs={[sync({ enabled: false, interval_seconds: null })]} onChanged={async () => {}} />);
  const shown = Number((screen.getByRole('combobox') as HTMLSelectElement).value);
  expect(shown).toBe(86400);
  fireEvent.click(screen.getByRole('switch', { name: 'Automatisch aktualisieren' }));
  await waitFor(() => expect(api).toHaveBeenCalled());
  expect(JSON.parse(api.mock.calls[0][1]!.body as string)).toEqual({ enabled: true, interval_seconds: shown });
});

it('explains an empty connection', () => {
  render(<ConfluenceSyncs sourceId="source-1" syncs={[]} onChanged={async () => {}} />);
  expect(screen.getByText('Über diese Verbindung ist noch kein Import eingerichtet.')).toBeTruthy();
});

it('adds API sources through the source form and shows their list endpoint instead of a Confluence edit link', () => {
  const apiSync = sync({
    source_name: 'Serviceware Knowledge', source_kind: 'api', scope_type: 'api', scope_value: 'POST /text/search #0123456789ab', root_page_title: 'Serviceware Knowledge',
    options: { ...sync().options, include_attachments: true, api: { list: { request: { method: 'POST', path: '/text/search', query: { lang: 'de' } } }, detail: { request: { method: 'GET', path: '/text/{id}' } }, content_paths: ['fragments[*].content'] } },
  });
  render(<ConfluenceSyncs kind="api" sourceId="source-1" syncs={[apiSync]} onChanged={async () => {}} />);
  expect(screen.getByRole('link', { name: /Quelle hinzufügen/ }).getAttribute('href')).toBe('/sources/new?kind=api&source=source-1');
  expect(screen.getByText('Umfang: POST /text/search?lang=de · inkl. Anhänge')).toBeTruthy();
  expect(screen.getByText('· Endpunkt: POST /text/search', { exact: false })).toBeTruthy();
  expect(screen.queryByRole('link', { name: 'Serviceware Knowledge bearbeiten' })).toBeNull();
});

it('explains an empty API connection', () => {
  render(<ConfluenceSyncs kind="api" sourceId="source-1" syncs={[]} onChanged={async () => {}} />);
  expect(screen.getByText('Über diese Verbindung ist noch keine Quelle eingerichtet.')).toBeTruthy();
});
