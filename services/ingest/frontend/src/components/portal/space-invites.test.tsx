// @vitest-environment jsdom
// Invitation links on a space page (owners) and the owners' overview of
// pending join requests.
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { PendingJoinRequests, SpaceInvites } from './space-invites';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));
vi.mock('next/navigation', async importOriginal => ({
  ...await importOriginal<typeof import('next/navigation')>(),
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);

const invite = {
  id: 'inv-1', collection_id: 'area-1', role: 'member', created_at: '2026-12-01T10:00:00Z',
  expires_at: '2026-12-31T10:00:00Z', expired: false, created_by: 'Ada', pending_count: 1,
};
const request = {
  id: 'req-1', collection_id: 'area-1', collection_name: 'Servicewissen', user_id: 'u-9', username: 'neu.person',
  team: null, account_type: 'local', registered_via_invite: true, role: 'member', status: 'pending',
  created_at: '2026-12-02T10:00:00Z', decided_at: null, decided_by: null,
};

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/collections/area-1/invites' && init?.method === 'POST') return { invite, token: 'wsi_secret' };
    if (path === '/api/v1/collections/area-1/invites') return { items: [invite] };
    if (path === '/api/v1/collections/area-1/join-requests') return { items: [request] };
    if (path === '/api/v1/collections/area-1/join-requests/req-1/approve') return { ...request, status: 'approved' };
    if (path === '/api/v1/join-requests') return { items: [request] };
    throw new Error(`unexpected ${String(path)}`);
  });
  fetcher.mockResolvedValue({ ok: true, status: 204 } as Response);
});

afterEach(cleanup);

it('offers only reader and member for a link -- never owner', async () => {
  render(<SpaceInvites collectionId="area-1" />);
  const select = await screen.findByLabelText('Rolle über den Link');
  const options = within(select).getAllByRole('option').map(option => option.textContent);
  expect(options).toEqual(['Leser', 'Mitglied']);
});

it('creates a link and shows it once, with the token in the URL fragment', async () => {
  render(<SpaceInvites collectionId="area-1" />);
  fireEvent.change(await screen.findByLabelText('Rolle über den Link'), { target: { value: 'member' } });
  fireEvent.click(screen.getByRole('button', { name: /Link erzeugen/ }));
  const link = await screen.findByLabelText('Neuer Einladungslink') as HTMLInputElement;
  expect(link.value).toBe(`${window.location.origin}/join#wsi_secret`);
  const [, init] = json.mock.calls.find(([path, options]) => path === '/api/v1/collections/area-1/invites' && options?.method === 'POST')!;
  expect(JSON.parse(String(init?.body))).toEqual({ role: 'member', expires_in_days: 30 });
});

it('revokes a link after confirmation', async () => {
  render(<SpaceInvites collectionId="area-1" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Einladungslink (Mitglied) widerrufen' }));
  const dialogButtons = screen.getAllByRole('button', { name: 'Widerrufen' });
  fireEvent.click(dialogButtons[dialogButtons.length - 1]);
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v1/collections/area-1/invites/inv-1', { method: 'DELETE' }));
  expect(await screen.findByText('Einladungslink widerrufen.')).toBeTruthy();
});

it('approves a pending request and reports the new access', async () => {
  const changed = vi.fn();
  render(<SpaceInvites collectionId="area-1" onAccessChanged={changed} />);
  expect(await screen.findByText('neu.person möchte als Mitglied beitreten')).toBeTruthy();
  expect(screen.getByText(/über den Link neu registriert/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Anfrage von neu.person bestätigen' }));
  expect(await screen.findByText('neu.person hat jetzt Zugriff als Mitglied.')).toBeTruthy();
  // Approval names the role the owner saw.
  const [, init] = json.mock.calls.find(([path]) => path === '/api/v1/collections/area-1/join-requests/req-1/approve')!;
  expect(JSON.parse(String(init?.body))).toEqual({ role: 'member' });
  expect(changed).toHaveBeenCalled();
});

it('keeps a stale request disabled when the backend refuses the decision', async () => {
  const base = json.getMockImplementation()!;
  json.mockImplementation(async (path, init) => {
    if (String(path).endsWith('/approve')) throw new ApiError(409, 'The request has changed; reload it and decide again');
    return base(path, init);
  });
  render(<SpaceInvites collectionId="area-1" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Anfrage von neu.person bestätigen' }));
  expect(await screen.findByText(/inzwischen geändert oder schon entschieden/)).toBeTruthy();
  expect((screen.getByRole('button', { name: 'Anfrage von neu.person bestätigen' }) as HTMLButtonElement).disabled).toBe(true);
});

it('the overview lists pending requests with their space and renders nothing without any', async () => {
  const { unmount } = render(<PendingJoinRequests />);
  expect(await screen.findByText('Beitrittsanfragen warten auf deine Entscheidung')).toBeTruthy();
  expect(screen.getByText(/Wissensbereich: Servicewissen/)).toBeTruthy();
  unmount();

  json.mockImplementation(async () => ({ items: [] }));
  const { container } = render(<PendingJoinRequests />);
  await waitFor(() => expect(json).toHaveBeenCalledWith('/api/v1/join-requests', { cache: 'no-store' }));
  expect(container.textContent).toBe('');
});
