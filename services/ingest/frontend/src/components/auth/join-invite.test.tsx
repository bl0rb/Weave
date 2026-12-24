// @vitest-environment jsdom
// /join: accepting an invitation link. Registering or joining only sends a
// request; the page says it waits for an owner.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { PENDING_INVITE_KEY } from '@/lib/invites';
import { JoinInvite } from './join-invite';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));
const refresh = vi.fn(async () => {});
const push = vi.fn();
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ refresh }) }));
vi.mock('next/navigation', async importOriginal => ({
  ...await importOriginal<typeof import('next/navigation')>(),
  useRouter: () => ({ push, refresh: vi.fn() }),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);
const preview = { collection_name: 'Servicewissen', collection_description: 'Anleitungen.', role: 'reader', expires_at: null };
const pending = { status: 'pending', request: { id: 'r1', collection_name: 'Servicewissen', role: 'reader', status: 'pending', created_at: '2026-12-02T10:00:00Z', decided_at: null } };

function signedIn(user: { username: string } | null) {
  fetcher.mockResolvedValue((user ? { ok: true, json: async () => user } : { ok: false, status: 401 }) as unknown as Response);
}

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
  window.sessionStorage.clear();
  window.history.replaceState(null, '', '/join#wsi_token');
});

afterEach(cleanup);

it('registers a new account and says the request waits for an owner', async () => {
  signedIn(null);
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/invites/inspect') return preview;
    if (path === '/api/v1/auth/invites/register') return pending;
    throw new Error(`unexpected ${String(path)}`);
  });
  render(<JoinInvite />);
  expect(await screen.findByText('Du bist eingeladen, dem Wissensbereich „Servicewissen“ als Leser beizutreten.')).toBeTruthy();
  // The token leaves the address bar and waits in session storage, never in returnTo.
  expect(window.location.hash).toBe('');
  expect(window.sessionStorage.getItem(PENDING_INVITE_KEY)).toBe('wsi_token');
  expect(screen.getByRole('link', { name: 'Anmelden und Beitritt anfragen' }).getAttribute('href')).toBe('/login?returnTo=%2Fjoin');

  fireEvent.change(screen.getByLabelText('Benutzername'), { target: { value: 'neu.person' } });
  // No email: an unverified address could block a colleague's first SSO sign-in.
  expect(screen.queryByLabelText('E-Mail-Adresse')).toBeNull();
  fireEvent.change(screen.getByLabelText('Passwort'), { target: { value: 'Sup3rSecret!' } });
  fireEvent.click(screen.getByRole('button', { name: 'Registrieren und Beitritt anfragen' }));

  expect(await screen.findByText('Anfrage gesendet')).toBeTruthy();
  expect(screen.getByText(/wartet auf die Bestätigung durch einen Besitzer/)).toBeTruthy();
  const [, init] = json.mock.calls.find(([path]) => path === '/api/v1/auth/invites/register')!;
  expect(JSON.parse(String(init?.body))).toEqual({ token: 'wsi_token', username: 'neu.person', password: 'Sup3rSecret!' });
  expect(window.sessionStorage.getItem(PENDING_INVITE_KEY)).toBeNull();
  // "Zum Portal" re-reads the new session before showing the portal.
  fireEvent.click(screen.getByRole('button', { name: 'Zum Portal' }));
  await waitFor(() => expect(push).toHaveBeenCalledWith('/'));
  expect(refresh).toHaveBeenCalled();
});

it('lets a signed-in person request to join', async () => {
  signedIn({ username: 'ada' });
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/invites/inspect') return preview;
    if (path === '/api/v1/auth/invites/join') return pending;
    throw new Error(`unexpected ${String(path)}`);
  });
  render(<JoinInvite />);
  expect(await screen.findByText('Angemeldet als ada.')).toBeTruthy();
  expect(screen.queryByLabelText('Benutzername')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Beitritt anfragen' }));
  expect(await screen.findByText('Anfrage gesendet')).toBeTruthy();
});

it('shows a taken username as such', async () => {
  signedIn(null);
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/invites/inspect') return preview;
    throw new ApiError(409, 'Username already in use');
  });
  render(<JoinInvite />);
  fireEvent.change(await screen.findByLabelText('Benutzername'), { target: { value: 'ada' } });
  fireEvent.change(screen.getByLabelText('Passwort'), { target: { value: 'Sup3rSecret!' } });
  fireEvent.click(screen.getByRole('button', { name: 'Registrieren und Beitritt anfragen' }));
  expect(await screen.findByText(/bereits vergeben/)).toBeTruthy();
});

it('says so when the link is invalid, revoked or expired', async () => {
  signedIn(null);
  json.mockRejectedValue(new ApiError(404, 'Invitation link is invalid or has expired'));
  render(<JoinInvite />);
  expect(await screen.findByText('Dieser Einladungslink ist ungültig, widerrufen oder abgelaufen.')).toBeTruthy();
  await waitFor(() => expect(window.sessionStorage.getItem(PENDING_INVITE_KEY)).toBeNull());
});

it('keeps the token and offers a retry when the check fails for another reason', async () => {
  signedIn(null);
  json.mockRejectedValueOnce(new ApiError(429, 'Too many requests')).mockResolvedValue(preview);
  render(<JoinInvite />);
  expect(await screen.findByText(/konnte gerade nicht geprüft werden/)).toBeTruthy();
  expect(window.sessionStorage.getItem(PENDING_INVITE_KEY)).toBe('wsi_token');
  fireEvent.click(screen.getByRole('button', { name: 'Erneut versuchen' }));
  expect(await screen.findByText(/Du bist eingeladen/)).toBeTruthy();
});

it('treats a visit without any token as an invalid link', async () => {
  window.history.replaceState(null, '', '/join');
  signedIn(null);
  render(<JoinInvite />);
  expect(await screen.findByText('Dieser Einladungslink ist ungültig, widerrufen oder abgelaufen.')).toBeTruthy();
  expect(json).not.toHaveBeenCalled();
});

it('checks a second link that is opened in the same tab', async () => {
  signedIn(null);
  json.mockRejectedValueOnce(new ApiError(404, 'Invitation link is invalid or has expired')).mockResolvedValue(preview);
  render(<JoinInvite />);
  expect(await screen.findByText('Dieser Einladungslink ist ungültig, widerrufen oder abgelaufen.')).toBeTruthy();

  window.history.replaceState(null, '', '/join#wsi_second');
  fireEvent(window, new HashChangeEvent('hashchange'));
  expect(await screen.findByText(/Du bist eingeladen/)).toBeTruthy();
  expect(window.location.hash).toBe('');
  expect(JSON.parse(String(json.mock.calls[1][1]?.body))).toEqual({ token: 'wsi_second' });

  // A step back to the address without a token changes nothing.
  fireEvent(window, new HashChangeEvent('hashchange'));
  expect(screen.getByText(/Du bist eingeladen/)).toBeTruthy();
  expect(json).toHaveBeenCalledTimes(2);
});

it('does not apply the answer for the previous link to a new one', async () => {
  signedIn({ username: 'ada' });
  let rejectJoin: (error: Error) => void = () => {};
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/invites/join') return new Promise((_, reject) => { rejectJoin = reject; });
    return { ...preview, collection_name: JSON.parse(String(init?.body)).token };
  });
  render(<JoinInvite />);
  fireEvent.click(await screen.findByRole('button', { name: 'Beitritt anfragen' }));
  window.history.replaceState(null, '', '/join#wsi_second');
  fireEvent(window, new HashChangeEvent('hashchange'));
  expect(await screen.findByText(/„wsi_second“/)).toBeTruthy();
  await act(async () => rejectJoin(new ApiError(404, 'Invitation link is invalid or has expired')));
  expect(screen.getByText(/„wsi_second“/)).toBeTruthy();
  expect(window.sessionStorage.getItem(PENDING_INVITE_KEY)).toBe('wsi_second');
  expect((screen.getByRole('button', { name: 'Beitritt anfragen' }) as HTMLButtonElement).disabled).toBe(false);
});
