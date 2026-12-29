// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import { AccessDialog, type AccessDialogCollection } from './access-dialog';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const api = vi.mocked(apiJson);

const owner = { user_id: 'u0', team_id: null, role: 'owner' as const, name: 'ada', team: null };
const collection: AccessDialogCollection = {
  collection_id: 'area-1', name: 'Servicewissen', visibility: 'restricted',
  grants: [
    owner,
    { user_id: 'u1', team_id: null, role: 'reader', name: 'jdoe', team: 'Service' },
    { user_id: null, team_id: 't-service', role: 'member', name: 'Service' },
  ],
};
const ownerOnly: AccessDialogCollection = { ...collection, grants: [owner] };
const teamsResponse = { items: [{ id: 't-service', name: 'Service', member_count: 4 }, { id: 't-recht', name: 'Recht', member_count: 2 }] };
const searchResponse = { items: [{ id: 'u2', username: 'msmith', display_name: null, team: 'Recht' }] };

let stored: AccessDialogCollection;

beforeEach(() => {
  stored = collection;
  api.mockReset();
  api.mockImplementation(async (path, init) => {
    if (path === '/api/v1/directory/teams') return teamsResponse;
    if (typeof path === 'string' && path.startsWith('/api/v1/directory/users')) return searchResponse;
    if (init?.method === 'PATCH') return { ...collection, ...JSON.parse(init.body as string) };
    if (path === '/api/v1/collections/area-1') return stored;
    throw new Error(`unexpected request: ${path}`);
  });
});
afterEach(cleanup);

async function open(current: AccessDialogCollection, { onClose = vi.fn(), onSaved = vi.fn(), listed = current } = {}) {
  stored = current;
  render(<AccessDialog collection={listed} onClose={onClose} onSaved={onSaved} />);
  await screen.findByRole('button', { name: 'Freigabe speichern' });
}

/** The dialog is a stepper like the bot editor: jump straight to a step. */
const step = (name: RegExp) => fireEvent.click(screen.getByRole('button', { name }));
const teamsLoaded = async () => { step(/Gruppen/); await screen.findByRole('checkbox', { name: /^Service/ }); };

it('keeps roles editable in public mode, since public only affects reading', async () => {
  await open(collection);
  fireEvent.click(screen.getByRole('radio', { name: /^Öffentlich/ }));
  await teamsLoaded();
  step(/Personen/);
  expect(screen.getByRole('combobox', { name: 'Rolle von ada' })).toBeTruthy();
  expect(screen.getByText(/alle Mitarbeitenden können/)).toBeTruthy();
});

it('updates the summary count as teams and persons are added', async () => {
  await open(ownerOnly);
  await teamsLoaded();
  expect(screen.getByText(/^1 Person kann/)).toBeTruthy();

  fireEvent.click(screen.getByRole('checkbox', { name: /^Service/ }));
  expect(await screen.findByText(/^5 Personen können/)).toBeTruthy();

  step(/Personen/);
  fireEvent.change(screen.getByPlaceholderText('Name oder Gruppe suchen …'), { target: { value: 'Max' } });
  fireEvent.click(await screen.findByRole('button', { name: /msmith/ }));
  expect(await screen.findByText(/^6 Personen können/)).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'msmith entfernen' }));
  expect(await screen.findByText(/^5 Personen können/)).toBeTruthy();
});

it('adds the first search hit on Enter as a reader', async () => {
  await open(ownerOnly);
  await teamsLoaded();
  step(/Personen/);
  const search = screen.getByPlaceholderText('Name oder Gruppe suchen …');
  fireEvent.change(search, { target: { value: 'Max' } });
  await waitFor(() => expect(api.mock.calls.some(([path]) => typeof path === 'string' && path.startsWith('/api/v1/directory/users'))).toBe(true));

  fireEvent.keyDown(search, { key: 'Enter' });
  expect(await screen.findByRole('button', { name: 'msmith entfernen' })).toBeTruthy();
  expect((screen.getByRole('combobox', { name: 'Rolle von msmith' }) as HTMLSelectElement).value).toBe('reader');
  expect((search as HTMLInputElement).value).toBe('');
});

it('saves the visibility and every grant with its role', async () => {
  const onSaved = vi.fn();
  await open({ ...collection, visibility: 'public' }, { onSaved });
  fireEvent.click(screen.getByRole('radio', { name: /^Ausgewählte/ }));
  step(/Personen/);
  fireEvent.change(screen.getByRole('combobox', { name: 'Rolle von jdoe' }), { target: { value: 'owner' } });
  await teamsLoaded();
  fireEvent.change(screen.getByRole('combobox', { name: 'Rolle von Service' }), { target: { value: 'reader' } });
  fireEvent.click(screen.getByRole('checkbox', { name: /^Recht/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigabe speichern' }));
  await waitFor(() => expect(onSaved).toHaveBeenCalled());

  const patchCall = api.mock.calls.find(([, init]) => init?.method === 'PATCH');
  expect(patchCall?.[0]).toBe('/api/v1/collections/area-1');
  expect(JSON.parse(patchCall?.[1]?.body as string)).toEqual({
    visibility: 'restricted',
    grants: [
      { user_id: 'u0', role: 'owner' },
      { user_id: 'u1', role: 'owner' },
      { team_id: 't-service', role: 'reader' },
      { team_id: 't-recht', role: 'member' },
    ],
    expected_grants: [
      { user_id: 'u0', role: 'owner' },
      { user_id: 'u1', role: 'reader' },
      { team_id: 't-service', role: 'member' },
    ],
  });
});

it('blocks saving without an owner', async () => {
  await open(collection);
  await teamsLoaded();
  step(/Personen/);
  fireEvent.change(screen.getByRole('combobox', { name: 'Rolle von ada' }), { target: { value: 'member' } });
  expect(screen.getByRole('alert').textContent).toContain('Besitzer');
  expect((screen.getByRole('button', { name: 'Freigabe speichern' }) as HTMLButtonElement).disabled).toBe(true);
});

it('shows the 422 detail and keeps the dialog open', async () => {
  api.mockImplementation(async (path, init) => {
    if (path === '/api/v1/directory/teams') return teamsResponse;
    if (typeof path === 'string' && path.startsWith('/api/v1/directory/users')) return searchResponse;
    if (init?.method === 'PATCH') throw new ApiError(422, 'Unknown user or team id(s): t-recht');
    if (path === '/api/v1/collections/area-1') return stored;
    throw new Error(`unexpected request: ${path}`);
  });
  const onSaved = vi.fn();
  const onClose = vi.fn();
  await open(collection, { onClose, onSaved });
  await teamsLoaded();
  fireEvent.click(screen.getByRole('button', { name: 'Freigabe speichern' }));

  expect(await screen.findByText('Unbekannte Personen oder Gruppen: t-recht')).toBeTruthy();
  expect(onSaved).not.toHaveBeenCalled();
  expect(onClose).not.toHaveBeenCalled();
});

it('filters groups and summarises everything on the review step', async () => {
  await open(collection);
  await teamsLoaded();
  fireEvent.change(screen.getByRole('searchbox', { name: 'Gruppen filtern' }), { target: { value: 'rech' } });
  expect(screen.queryByRole('checkbox', { name: /^Service/ })).toBeNull();
  expect(screen.getByRole('checkbox', { name: /^Recht/ })).toBeTruthy();

  step(/Überprüfen/);
  expect(screen.getByText('Service (Mitglied)')).toBeTruthy();
  expect(screen.getByText('Alles bereit zum Speichern.')).toBeTruthy();
});

it('marks the people step and lists the problem on review when no owner is left', async () => {
  await open(collection);
  step(/Personen/);
  fireEvent.change(screen.getByRole('combobox', { name: 'Rolle von ada' }), { target: { value: 'reader' } });
  expect(screen.getAllByRole('img', { name: 'Dieser Schritt braucht Aufmerksamkeit' })).toHaveLength(1);
  step(/Überprüfen/);
  fireEvent.click(screen.getByRole('button', { name: 'Personen' }));
  expect(screen.getByRole('combobox', { name: 'Rolle von ada' })).toBeTruthy();
});

it('starts from the stored access, not from the listed one, and sends the grants only when they were edited', async () => {
  await open(ownerOnly, { listed: collection });
  step(/Personen/);
  expect(screen.queryByRole('button', { name: 'jdoe entfernen' })).toBeNull();
  step(/Zugriff/);
  fireEvent.click(screen.getByRole('radio', { name: /^Öffentlich/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigabe speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(true));
  const patch = api.mock.calls.find(([, init]) => init?.method === 'PATCH');
  expect(JSON.parse(patch?.[1]?.body as string)).toEqual({ visibility: 'public' });
});

it('leaves the visibility out of the request when only people were changed', async () => {
  await open({ ...collection, visibility: 'public' });
  step(/Personen/);
  fireEvent.click(screen.getByRole('button', { name: 'jdoe entfernen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigabe speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(true));
  const patch = api.mock.calls.find(([, init]) => init?.method === 'PATCH');
  expect(Object.keys(JSON.parse(patch?.[1]?.body as string))).toEqual(['grants', 'expected_grants']);
});

it('explains that somebody else changed the access meanwhile', async () => {
  const onSaved = vi.fn();
  await open(collection, { onSaved });
  const previous = api.getMockImplementation()!;
  api.mockImplementation(async (path, init) => {
    if (init?.method === 'PATCH') throw new ApiError(409, 'The access list has changed meanwhile; reload it and try again');
    return previous(path, init);
  });
  step(/Personen/);
  fireEvent.click(screen.getByRole('button', { name: 'jdoe entfernen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Freigabe speichern' }));
  expect(await screen.findByText(/^Die Freigabe wurde inzwischen geändert\./)).toBeTruthy();
  expect(onSaved).not.toHaveBeenCalled();
});

it('offers no editor when the stored access cannot be loaded', async () => {
  api.mockImplementation(async () => { throw new ApiError(503, 'down'); });
  render(<AccessDialog collection={collection} onClose={vi.fn()} onSaved={vi.fn()} />);
  expect(await screen.findByRole('alert')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Freigabe speichern' })).toBeNull();
});

it('does not take over a hit of the previous query on Enter', async () => {
  await open(ownerOnly);
  step(/Personen/);
  const search = screen.getByPlaceholderText('Name oder Gruppe suchen …');
  fireEvent.change(search, { target: { value: 'ms' } });
  await screen.findByRole('button', { name: /msmith/ });
  fireEvent.change(search, { target: { value: 'boris' } });
  expect(screen.queryByRole('button', { name: /msmith/ })).toBeNull();
  expect(screen.queryByText('Keine Person gefunden.')).toBeNull();
  fireEvent.keyDown(search, { key: 'Enter' });
  await act(async () => {});
  expect(screen.queryByRole('button', { name: 'msmith entfernen' })).toBeNull();
});
