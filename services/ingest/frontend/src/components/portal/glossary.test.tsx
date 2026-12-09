// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiFetch, apiJson } from '@/lib/api';
import type { GlossaryEntry } from '@/lib/glossary';
import { CatalogGlossary, SpaceGlossary } from './glossary';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);

function entry(overrides: Partial<GlossaryEntry>): GlossaryEntry {
  return {
    id: 'g1', term: 'KV', meaning: 'Kostenvoranschlag', note: '', status: 'approved', own: false, proposed_by_name: '',
    reviewed_at: null, created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z', ...overrides,
  };
}

const approved = entry({});
const ownProposal = entry({ id: 'g2', term: 'BV', meaning: 'Betriebsvereinbarung', status: 'proposed', own: true });

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
  fetcher.mockResolvedValue({ ok: true } as Response);
});

afterEach(cleanup);

it('lets every user look up approved entries and propose one, showing their own proposals with status', async () => {
  json.mockImplementation(async (_path, init) => init?.method === 'POST'
    ? entry({ id: 'g3', term: 'ZV', meaning: 'Zielvereinbarung', status: 'proposed', own: true })
    : { items: [approved, ownProposal], can_review: false });
  render(<CatalogGlossary />);
  expect(await screen.findByText('Kostenvoranschlag')).toBeTruthy();
  const own = screen.getByRole('list', { name: 'Deine Vorschläge' });
  expect(within(own).getByText('Vorgeschlagen')).toBeTruthy();
  expect(screen.queryByText('Vorschläge prüfen')).toBeNull();
  expect(screen.queryByRole('button', { name: 'KV freigeben' })).toBeNull();
  expect(screen.queryByRole('button', { name: 'KV bearbeiten' })).toBeNull();

  fireEvent.change(screen.getByLabelText('Glossar durchsuchen'), { target: { value: 'zzz' } });
  expect(screen.getByText('Keine passenden Einträge.')).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'Eintrag vorschlagen' }));
  fireEvent.change(screen.getByLabelText(/Abkürzung/), { target: { value: 'ZV' } });
  fireEvent.change(screen.getByLabelText(/^Bedeutung/), { target: { value: 'Zielvereinbarung' } });
  fireEvent.click(screen.getByRole('button', { name: 'Vorschlagen' }));
  await screen.findByText('Danke! Dein Vorschlag wird geprüft.');
  const post = json.mock.calls.find(([, init]) => init?.method === 'POST');
  expect(post?.[0]).toBe('/api/v1/glossary');
  expect(JSON.parse(String(post?.[1]?.body))).toEqual({ term: 'ZV', meaning: 'Zielvereinbarung', note: '', approve: false });
});

it('shows reviewers the proposal queue and approves an entry', async () => {
  const proposal = entry({ id: 'g2', term: 'BV', meaning: 'Betriebsvereinbarung', status: 'proposed', proposed_by_name: 'ada' });
  json.mockImplementation(async (path, init) => init?.method === 'POST' ? { ...proposal, status: 'approved' } : { items: [approved, proposal], can_review: true });
  render(<CatalogGlossary />);
  const queue = await screen.findByRole('list', { name: 'Vorschläge prüfen' });
  expect(within(queue).getByText('Vorgeschlagen von ada')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Eintrag hinzufügen' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'KV bearbeiten' })).toBeTruthy();
  fireEvent.click(within(queue).getByRole('button', { name: 'BV freigeben' }));
  await screen.findByText('Eintrag freigegeben.');
  expect(json).toHaveBeenCalledWith('/api/v1/glossary/g2/approve', { method: 'POST' });
});

it('lets reviewers re-approve or delete a rejected entry', async () => {
  const rejected = entry({ id: 'g5', term: 'AZ', meaning: 'Arbeitszeit', status: 'rejected', proposed_by_name: 'ada' });
  json.mockImplementation(async (_path, init) => init?.method === 'POST' ? { ...rejected, status: 'approved' } : { items: [approved, rejected], can_review: true });
  render(<CatalogGlossary />);
  const list = await screen.findByRole('list', { name: 'Abgelehnte Einträge', hidden: true });
  expect(screen.getByText('Abgelehnt (1)')).toBeTruthy();
  expect(within(list).getByRole('button', { name: 'AZ löschen', hidden: true })).toBeTruthy();
  fireEvent.click(within(list).getByRole('button', { name: 'AZ freigeben', hidden: true }));
  await screen.findByText('Eintrag freigegeben.');
  expect(json).toHaveBeenCalledWith('/api/v1/glossary/g5/approve', { method: 'POST' });
});

const spaceGlossary = {
  items: [
    { entry_id: 'g1', term: 'KV', meaning: 'Kostenvoranschlag', note: '', override_meaning: null, effective_meaning: 'Kostenvoranschlag' },
    { entry_id: 'g4', term: 'AU', meaning: 'Arbeitsunfähigkeit', note: '', override_meaning: 'Außenumsatz', effective_meaning: 'Außenumsatz' },
  ],
};

it('shows a space its effective glossary read-only for non-owners', async () => {
  json.mockResolvedValue({ ...spaceGlossary, can_edit: false });
  render(<SpaceGlossary collectionId="area-1" />);
  expect(await screen.findByText('Außenumsatz')).toBeTruthy();
  expect(screen.getByText('Eigene Bedeutung in diesem Bereich')).toBeTruthy();
  expect(screen.getByText('Kundenweite Bedeutung')).toBeTruthy();
  expect(screen.getByText('Kundenweit: Arbeitsunfähigkeit')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Einträge auswählen' })).toBeNull();
  expect(json).toHaveBeenCalledWith('/api/v1/collections/area-1/glossary', expect.objectContaining({ cache: 'no-store' }));
});

it('lets the owner select entries with an own meaning and saves the selection', async () => {
  const catalog = [approved, entry({ id: 'g4', term: 'AU', meaning: 'Arbeitsunfähigkeit' }), entry({ id: 'g5', term: 'BV', meaning: 'Betriebsvereinbarung' })];
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'PUT') return { items: [], can_edit: true };
    if (String(path).startsWith('/api/v1/glossary')) return { items: catalog, can_review: false };
    return { ...spaceGlossary, can_edit: true };
  });
  render(<SpaceGlossary collectionId="area-1" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Einträge auswählen' }));
  await screen.findByRole('checkbox', { name: /Betriebsvereinbarung/ });
  // Preselected with the stored override; KV dropped, BV added with its own meaning.
  expect((screen.getByLabelText('Eigene Bedeutung für AU (optional)') as HTMLTextAreaElement).value).toBe('Außenumsatz');
  fireEvent.click(screen.getByRole('checkbox', { name: /KV/ }));
  fireEvent.click(screen.getByRole('checkbox', { name: /BV/ }));
  fireEvent.change(screen.getByLabelText('Eigene Bedeutung für BV (optional)'), { target: { value: ' Bauvorhaben ' } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await screen.findByText('Glossar gespeichert.');
  const put = json.mock.calls.find(([, init]) => init?.method === 'PUT');
  expect(put?.[0]).toBe('/api/v1/collections/area-1/glossary');
  await waitFor(() => expect(JSON.parse(String(put?.[1]?.body))).toEqual({
    items: [{ entry_id: 'g4', override_meaning: 'Außenumsatz' }, { entry_id: 'g5', override_meaning: 'Bauvorhaben' }],
  }));
});
