// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import type { ImportSource } from '@/lib/imports';
import { WebsiteSetupDialog } from './website-setup-dialog';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
// No client-side test cooldown: the release-and-retest button is enabled right after the failed test.
vi.mock('@/lib/imports', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/imports')>(), TEST_COOLDOWN_FALLBACK_MS: 0 }));
const auth = vi.hoisted(() => ({ user: { role: 'user' } }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
const api = vi.mocked(apiJson);

// The backend's English operator text (app/services/safe_fetch.py), never shown to portal users.
const RAW_DETAIL = "fetching https://intranet.example failed: 'intranet.example' is not an allowed target: non-public addresses are rejected by default.";
const BLOCKED = { ok: false, detail: RAW_DETAIL, server_kind: null, code: 'private_target_blocked' as const };
const source: ImportSource = {
  id: 'w', name: 'Intranet', kind: 'website', base_url: 'https://intranet.example', server_kind: '', auth_type: 'none', has_credential: false, allow_private_target: false,
} as ImportSource;

let testResponses: unknown[] = [];

beforeEach(() => {
  auth.user = { role: 'user' };
  testResponses = [BLOCKED];
  api.mockReset();
  api.mockImplementation(async (path, options) => {
    if (path === '/api/v1/import/sources' && options?.method === 'POST') return source;
    if (path === '/api/v1/import/sources/w' && options?.method === 'PATCH') return { ...source, allow_private_target: true };
    if (path === '/api/v1/import/sources/w/test') return testResponses.shift();
    return {};
  });
});
afterEach(cleanup);

function submit() {
  fireEvent.change(screen.getByRole('textbox', { name: /^Basis-URL/ }), { target: { value: 'https://intranet.example' } });
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung hinzufügen' }));
}

it('explains a blocked intranet host to a user in German instead of the raw backend detail', async () => {
  render(<WebsiteSetupDialog onClose={() => {}} onCreated={() => {}} />);
  expect(screen.getByText('Interne Ziele kann nur die Administration freigeben (zentral für den Host).')).toBeTruthy();
  submit();
  await screen.findByText(/Bitte die Administration, den Host für Importe freizugeben\./);
  expect(screen.getByText(/^Verbindung fehlgeschlagen: Diese Adresse liegt in einem internen Netz/)).toBeTruthy();
  expect(screen.queryByText(/not an allowed target/)).toBeNull();
  expect(screen.queryByRole('button', { name: /Internes Ziel freigeben und erneut prüfen/ })).toBeNull();
});

it('keeps the backend detail for any other test failure', async () => {
  testResponses = [{ ok: false, detail: 'https://intranet.example returned HTTP 503 (server error)', server_kind: null, code: null }];
  render(<WebsiteSetupDialog onClose={() => {}} onCreated={() => {}} />);
  submit();
  await screen.findByText('Verbindung fehlgeschlagen: https://intranet.example hat HTTP 503 zurückgegeben (Serverfehler)');
});

it('lets an admin release the internal target of the new connection and test it again', async () => {
  auth.user = { role: 'admin' };
  testResponses = [BLOCKED, { ok: true, detail: 'Reachable (HTTP 200)', server_kind: 'website', code: null }];
  const onCreated = vi.fn();
  render(<WebsiteSetupDialog onClose={() => {}} onCreated={onCreated} />);
  submit();
  await screen.findByText(/Gib das interne Ziel für diese Verbindung frei/);
  expect(screen.queryByText(/not an allowed target/)).toBeNull();

  fireEvent.click(await screen.findByRole('button', { name: 'Internes Ziel freigeben und erneut prüfen' }));
  await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
  const patch = api.mock.calls.find(([path, init]) => path === '/api/v1/import/sources/w' && init?.method === 'PATCH');
  expect(JSON.parse(patch?.[1]?.body as string)).toEqual({ allow_private_target: true });
  expect(api.mock.calls.filter(([path]) => path === '/api/v1/import/sources/w/test')).toHaveLength(2);
  expect(onCreated.mock.calls[0][0]).toMatchObject({ id: 'w', allow_private_target: true, server_kind: 'website' });
});

it('tells an admin that a released connection redirects to another internal address', async () => {
  auth.user = { role: 'admin' };
  testResponses = [BLOCKED, BLOCKED];
  render(<WebsiteSetupDialog onClose={() => {}} onCreated={() => {}} />);
  submit();
  fireEvent.click(await screen.findByRole('button', { name: 'Internes Ziel freigeben und erneut prüfen' }));
  await screen.findByText(/leitet auf eine andere interne Adresse oder einen anderen Port weiter/);
  // Released already: a second release would change nothing.
  expect(screen.queryByRole('button', { name: /Internes Ziel freigeben und erneut prüfen/ })).toBeNull();
});
