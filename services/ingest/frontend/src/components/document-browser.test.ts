// @vitest-environment jsdom
import { createElement } from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiFetch } from '@/lib/api';
import { DocumentBrowser, encodeFolderPath } from './document-browser';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiFetch: vi.fn() }));
const fetchMock = vi.mocked(apiFetch);

it('encodes each folder segment but keeps the separators', () => {
  expect(encodeFolderPath('Q1#draft')).toBe('Q1%23draft');
  expect(encodeFolderPath('a?b/c d/100%')).toBe('a%3Fb/c%20d/100%25');
  expect(encodeFolderPath('Reports/2024')).toBe('Reports/2024');
});

// Deleting a folder or a job and restarting a folder only happen
// after a confirmation that names what is affected.
const job = (id: string, filename: string) => ({
  id, original_filename: filename, status: 'FINISHED', tags: [], created_at: '2026-11-01T10:00:00Z',
  processing_info: { settings: { folder: 'Berichte' } },
});

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (path, init) => {
    if (String(path).startsWith('/api/v1/jobs') && !init?.method) {
      return Response.json({ items: [job('j1', 'a.pdf'), job('j2', 'b.pdf')] });
    }
    return Response.json({});
  });
});
afterEach(cleanup);

const mutations = () => fetchMock.mock.calls.filter(([, init]) => init?.method).map(([path, init]) => `${init?.method} ${path}`);

async function openBrowser() {
  render(createElement(DocumentBrowser, { endpoint: 'jobs', allowDelete: true }));
  await screen.findByText('a.pdf');
}

function dialog(title: string) {
  return within(screen.getByRole('heading', { name: title }).parentElement!.parentElement!);
}

it('asks before deleting a folder and names the number of jobs', async () => {
  await openBrowser();
  fireEvent.click(screen.getByRole('button', { name: 'Ordner „Berichte“ löschen' }));
  const confirm = dialog('Ordner „Berichte“ löschen?');
  expect(confirm.getByText('2 Aufträge in diesem Ordner werden mit ihren Ergebnissen endgültig gelöscht.')).toBeTruthy();
  fireEvent.click(confirm.getByRole('button', { name: 'Abbrechen' }));
  expect(screen.queryByRole('heading', { name: 'Ordner „Berichte“ löschen?' })).toBeNull();
  expect(mutations()).toEqual([]);

  fireEvent.click(screen.getByRole('button', { name: 'Ordner „Berichte“ löschen' }));
  fireEvent.click(dialog('Ordner „Berichte“ löschen?').getByRole('button', { name: 'Löschen' }));
  await waitFor(() => expect(mutations()).toEqual(['DELETE http://localhost:8000/api/v1/folders/Berichte?expected_jobs=2']));
  await waitFor(() => expect(screen.queryByRole('heading', { name: 'Ordner „Berichte“ löschen?' })).toBeNull());
});

it('asks before restarting a folder', async () => {
  await openBrowser();
  fireEvent.click(screen.getByRole('button', { name: 'Ordner „Berichte“ neu starten' }));
  const confirm = dialog('Ordner „Berichte“ neu starten?');
  expect(mutations()).toEqual([]);
  fireEvent.click(confirm.getByRole('button', { name: 'Neu starten' }));
  await waitFor(() => expect(mutations()).toEqual(['POST /api/v1/folders/Berichte/restart?expected_jobs=2']));
});

it('asks before deleting a single job', async () => {
  await openBrowser();
  const row = screen.getByText('a.pdf').closest('tr')!;
  fireEvent.click(within(row).getByRole('button', { name: 'Löschen' }));
  const confirm = dialog('„a.pdf“ löschen?');
  expect(mutations()).toEqual([]);
  fireEvent.click(confirm.getByRole('button', { name: 'Löschen' }));
  await waitFor(() => expect(mutations()).toEqual(['DELETE http://localhost:8000/api/v1/jobs/j1']));
});

it('names every job of the folder while the list is filtered', async () => {
  const all = ['a.pdf', 'b.pdf', 'c.pdf'].map((name, index) => job(`j${index}`, name));
  fetchMock.mockImplementation(async (path, init) => {
    if (init?.method) return Response.json({});
    return Response.json({ items: String(path).includes('q=') ? all.slice(0, 1) : all });
  });
  await openBrowser();
  fireEvent.change(screen.getByRole('textbox', { name: 'Dateiname suchen' }), { target: { value: 'a.pdf' } });
  fireEvent.click(screen.getByRole('button', { name: 'Filter anwenden' }));
  await waitFor(() => expect(screen.queryByText('b.pdf')).toBeNull());
  fireEvent.click(screen.getByRole('button', { name: 'Ordner „Berichte“ löschen' }));
  await screen.findByText('3 Aufträge in diesem Ordner werden mit ihren Ergebnissen endgültig gelöscht.');
  fireEvent.click(dialog('Ordner „Berichte“ löschen?').getByRole('button', { name: 'Löschen' }));
  await waitFor(() => expect(mutations()).toEqual(['DELETE http://localhost:8000/api/v1/folders/Berichte?expected_jobs=3']));
});

it('sorts jobs without a page count below the others', async () => {
  const pages: Record<string, number | undefined> = { 'a.pdf': 3, 'b.pdf': undefined, 'c.pdf': 120, 'd.pdf': undefined, 'e.pdf': 50 };
  fetchMock.mockImplementation(async () => Response.json({
    items: Object.entries(pages).map(([name, count]) => ({
      ...job(name, name), processing_info: { settings: { folder: 'Berichte' }, execution: count === undefined ? {} : { page_count: count } },
    })),
  }));
  await openBrowser();
  const sort = screen.getByRole('button', { name: /^Seiten/ });
  fireEvent.click(sort);
  fireEvent.click(sort);
  expect(screen.getAllByText(/^[a-e]\.pdf$/).map(node => node.textContent)).toEqual(['c.pdf', 'e.pdf', 'a.pdf', 'd.pdf', 'b.pdf']);
});

it('reports a failed first load instead of an empty list', async () => {
  fetchMock.mockImplementation(async () => new Response('', { status: 503 }));
  vi.resetModules();
  const { DocumentBrowser: Fresh } = await import('./document-browser');
  render(createElement(Fresh, { endpoint: 'jobs' }));
  expect(screen.queryByText('Noch keine Dokumente')).toBeNull();
  expect((await screen.findByRole('alert')).textContent).toContain('Dokumente konnten nicht geladen werden.');
  expect(screen.queryByText('Noch keine Dokumente')).toBeNull();
});
