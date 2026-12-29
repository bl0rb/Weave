// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiFetch, apiJson } from '@/lib/api';
import { UsersTab } from './users-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn(), apiFetch: vi.fn() }));
const api = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);
const user = { id: 'alice', username: 'alice', email: 'alice@example.com', role: 'user', team_id: 'a', team_ids: ['a'], is_active: true, oidc_provider_id: null, created_at: '2026-09-08T00:00:00Z' };

beforeEach(() => {
  api.mockReset();
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [user] };
    if (path === '/api/v1/auth/admin/teams') return { items: [{ id: 'a', name: 'Legal' }, { id: 'b', name: 'Finance' }] };
    return user;
  });
});
afterEach(cleanup);

it('saves multiple memberships without a primary team field', async () => {
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice bearbeiten' }));
  expect(screen.queryByRole('combobox', { name: 'Hauptteam' })).toBeNull();
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Finance' }));
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, options]) => options?.method === 'PATCH')).toBe(true));
  const mutation = api.mock.calls.find(([, options]) => options?.method === 'PATCH');
  const body = JSON.parse(mutation?.[1]?.body as string);
  expect(body).toMatchObject({ team_ids: ['a', 'b'], team_roles: { a: 'member', b: 'member' } });
  expect(body).not.toHaveProperty('team_id');
});

it('clears all memberships when unchecking every team', async () => {
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice bearbeiten' }));
  fireEvent.click(screen.getByRole('checkbox', { name: /^Legal/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, options]) => options?.method === 'PATCH')).toBe(true));
  const mutation = api.mock.calls.find(([, options]) => options?.method === 'PATCH');
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual(expect.objectContaining({ team_ids: [], team_roles: {} }));
});

it('warns that a bot admin also needs a knowledge-space grant, when creating and editing', async () => {
  const hint = /mindestens einen Wissensbereich/;
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice bearbeiten' }));
  expect(screen.queryByText(hint)).toBeNull();
  fireEvent.change(screen.getByRole('combobox', { name: /^Rolle/ }), { target: { value: 'bot_admin' } });
  expect(screen.getByText(hint)).toBeTruthy();
  fireEvent.change(screen.getByRole('combobox', { name: /^Rolle/ }), { target: { value: 'admin' } });
  expect(screen.queryByText(hint)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }));

  fireEvent.click(screen.getByRole('button', { name: 'Nutzer anlegen' }));
  fireEvent.change(screen.getByRole('combobox', { name: /^Rolle/ }), { target: { value: 'bot_admin' } });
  expect(screen.getByText(hint)).toBeTruthy();
});

it('requires a successor before deleting the last owner of a knowledge space', async () => {
  const bob = { ...user, id: 'bob', username: 'bob', email: 'bob@example.com' };
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [user, bob] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/auth/admin/users/alice/ownership') return { collections: [{ id: 'c1', name: 'Rechtswissen', sole_owner: true }], bots: [] };
    return user;
  });
  fetcher.mockResolvedValue({ ok: true } as Response);
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice löschen' }));
  expect(await screen.findByText(/Rechtswissen/)).toBeTruthy();
  const confirm = screen.getAllByRole('button', { name: 'Nutzer löschen' }).at(-1) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  fireEvent.change(screen.getByRole('combobox', { name: 'Nachfolger für alle Besitzerrollen' }), { target: { value: 'bob' } });
  expect(confirm.disabled).toBe(false);
  fireEvent.click(confirm);
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v1/auth/admin/users/alice?successor_id=bob', { method: 'DELETE' }));
});

it('keeps deletion disabled and shows the error when the ownership lookup fails', async () => {
  const { ApiError } = await vi.importActual<typeof import('@/lib/api')>('@/lib/api');
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [user] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/auth/admin/users/alice/ownership') throw new ApiError(500, 'Besitz nicht ladbar');
    return user;
  });
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice löschen' }));
  expect(await screen.findByText('Besitz nicht ladbar')).toBeTruthy();
  const confirm = screen.getAllByRole('button', { name: 'Nutzer löschen' }).at(-1) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
});

async function savedBody(edit: () => void) {
  render(<UsersTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'alice bearbeiten' }));
  edit();
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, options]) => options?.method === 'PATCH')).toBe(true));
  return JSON.parse(api.mock.calls.find(([, options]) => options?.method === 'PATCH')?.[1]?.body as string);
}

it('leaves an unchanged login-group role and placeholder address out of the update', async () => {
  const ssoAdmin = { ...user, role: 'admin', role_from_oidc: true, email: 'abc@entra.oidc.invalid' };
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [ssoAdmin] };
    if (path === '/api/v1/auth/admin/teams') return { items: [{ id: 'a', name: 'Legal' }, { id: 'b', name: 'Finance' }] };
    return ssoAdmin;
  });
  expect(await savedBody(() => fireEvent.click(screen.getByRole('checkbox', { name: 'Finance' }))))
    .toEqual({ team_ids: ['a', 'b'], team_roles: { a: 'member', b: 'member' } });
});

it('deactivates an account without sending its other fields', async () => {
  expect(await savedBody(() => fireEvent.click(screen.getByRole('switch', { name: 'Aktiv' })))).toEqual({ is_active: false });
});

it('sends a changed role and address', async () => {
  expect(await savedBody(() => {
    fireEvent.change(screen.getByRole('combobox', { name: /^Rolle/ }), { target: { value: 'admin' } });
    fireEvent.change(screen.getByRole('textbox', { name: 'E-Mail' }), { target: { value: 'alice@example.org' } });
  })).toEqual({ role: 'admin', email: 'alice@example.org' });
});

it('assigns an account whose provider was deleted to another provider', async () => {
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [{ ...user, oidc_provider_missing: true }] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/auth/admin/providers') return { items: [{ id: 'p-new', display_name: 'Firmen-Login' }] };
    return user;
  });
  render(<UsersTab />);
  expect(await screen.findByText('Anbieter gelöscht')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'alice bearbeiten' }));
  await screen.findByRole('option', { name: 'Firmen-Login' });
  fireEvent.change(screen.getByRole('combobox', { name: /^Neuer Anbieter/ }), { target: { value: 'p-new' } });
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, options]) => options?.method === 'PATCH')).toBe(true));
  const mutation = api.mock.calls.find(([, options]) => options?.method === 'PATCH');
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual({ oidc_provider_id: 'p-new' });
});

it.each([
  ['p-right', '', { oidc_provider_id: 'p-right' }],
  ['', 'NewPassword1', { password: 'NewPassword1' }],
  ['p-wrong', 'NewPassword1', { password: 'NewPassword1', oidc_provider_id: 'p-wrong' }],
])('lets an assignment without a sign-in be changed to "%s" with the password "%s"', async (provider, password, expected) => {
  const pending = { ...user, oidc_provider_id: 'p-wrong', oidc_assignment_pending: true };
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/users') return { items: [pending] };
    if (path === '/api/v1/auth/admin/teams') return { items: [] };
    if (path === '/api/v1/auth/admin/providers') {
      return { items: [{ id: 'p-wrong', display_name: 'Falsch' }, { id: 'p-right', display_name: 'Richtig' }] };
    }
    return pending;
  });
  render(<UsersTab />);
  expect(await screen.findByText('Anmeldung ausstehend')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'alice bearbeiten' }));
  await screen.findByRole('option', { name: 'Richtig' });
  const field = screen.getByRole('combobox', { name: /^Neuer Anbieter/ }) as HTMLSelectElement;
  expect(field.value).toBe('p-wrong');
  fireEvent.change(field, { target: { value: provider } });
  fireEvent.change(document.querySelector('input[type="password"]') as HTMLInputElement, { target: { value: password } });
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, options]) => options?.method === 'PATCH')).toBe(true));
  const mutation = api.mock.calls.find(([, options]) => options?.method === 'PATCH');
  expect(JSON.parse(mutation?.[1]?.body as string)).toEqual(expected);
});
