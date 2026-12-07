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
  await waitFor(() => expect(mutations()).toEqual(['DELETE http://localhost:8000/api/v1/folders/Berichte']));
  await waitFor(() => expect(screen.queryByRole('heading', { name: 'Ordner „Berichte“ löschen?' })).toBeNull());
});

it('asks before restarting a folder', async () => {
  await openBrowser();
  fireEvent.click(screen.getByRole('button', { name: 'Ordner „Berichte“ neu starten' }));
  const confirm = dialog('Ordner „Berichte“ neu starten?');
  expect(mutations()).toEqual([]);
  fireEvent.click(confirm.getByRole('button', { name: 'Neu starten' }));
  await waitFor(() => expect(mutations()).toEqual(['POST /api/v1/folders/Berichte/restart']));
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
