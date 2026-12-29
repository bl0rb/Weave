// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiFetch, apiJson } from '@/lib/api';
import type { ImportSource, ImportSync } from '@/lib/imports';
import { ApiConnectionsTab } from './api-connections-tab';
import { ConfluenceConnectionsTab } from './confluence-connections-tab';
import { WebsiteConnectionsTab } from './website-connections-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiFetch: vi.fn(), apiJson: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ user: { role: 'user' } }) }));
const api = vi.mocked(apiJson);

const source = (kind: 'confluence' | 'website' | 'api', overrides: Partial<ImportSource> = {}): ImportSource => ({
  id: 's1', name: 'Wiki', kind, base_url: 'https://wiki.example', server_kind: kind === 'confluence' ? 'cloud' : kind,
  auth_type: 'bearer', auth_username: '', has_credential: true, last_validated_at: null, created_at: '2026-10-01T00:00:00Z', ...overrides,
});
const sync = (id: string, enabled: boolean, sourceId = 's1'): ImportSync => ({
  id, source_id: sourceId, source_name: 'Wiki', scope_type: 'space', scope_value: id, root_page_title: '', collection_id: 'a', collection_name: 'Service',
  enabled, interval_seconds: enabled ? 86400 : null, last_success_at: null, last_error: null, next_refresh_at: null, last_run: null, created_at: '2026-10-01T00:00:00Z',
  options: {},
} as unknown as ImportSync);

let sources: ImportSource[];
let syncs: ImportSync[];
let runTest: () => Promise<unknown>;

beforeEach(() => {
  sources = []; syncs = [];
  runTest = async () => ({ ok: true, detail: null, server_kind: 'cloud' });
  vi.mocked(apiFetch).mockReset();
  vi.mocked(apiFetch).mockResolvedValue(Response.json({ status: 'deleted' }));
  api.mockReset();
  api.mockImplementation(async (path, init) => {
    if (path.endsWith('/test')) return runTest();
    if (init?.method === 'PATCH') return { ...sources[0], server_kind: '' };
    if (init?.method === 'POST') return source('website', { id: 'new', server_kind: '' });
    if (path === '/api/v1/import/sources') return { items: sources };
    if (path === '/api/v1/import/syncs') return { items: syncs };
    return { items: [] };
  });
});
afterEach(cleanup);

const requests = (method: string) => api.mock.calls.filter(([, init]) => init?.method === method);
const deletions = () => vi.mocked(apiFetch).mock.calls.filter(([, init]) => init?.method === 'DELETE').map(([path]) => path);

it.each([
  { Tab: ConfluenceConnectionsTab, kind: 'confluence' as const, auth_type: 'cloud_basic' as const, user: 'E-Mail-Adresse des Atlassian-Kontos', secret: /^API-Token/, body: { credential: 'neu', auth_username: 'ada@example.com' } },
  { Tab: ConfluenceConnectionsTab, kind: 'confluence' as const, auth_type: 'pat_bearer' as const, user: null, secret: /^Persönlicher Zugriffstoken/, body: { credential: 'neu' } },
  { Tab: WebsiteConnectionsTab, kind: 'website' as const, auth_type: 'http_basic' as const, user: 'Benutzername', secret: /^Passwort/, body: { credential: 'neu', auth_username: 'ada@example.com' } },
])('replaces the credentials of a $auth_type connection in place and tests it again', async ({ Tab, kind, auth_type, user, secret, body }) => {
  sources = [source(kind, { auth_type, auth_username: 'alt@example.com' })];
  render(<Tab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Zugangsdaten von Wiki ersetzen' }));
  if (user) fireEvent.change(screen.getByLabelText(user), { target: { value: 'ada@example.com' } });
  fireEvent.change(screen.getByLabelText(secret), { target: { value: ' neu ' } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern und prüfen' }));
  expect(await screen.findByText('Verbindung erfolgreich')).toBeTruthy();
  expect(requests('PATCH').map(([path, init]) => [path, JSON.parse(init!.body as string)])).toEqual([['/api/v1/import/sources/s1', body]]);
  expect(requests('POST').map(([path]) => path)).toEqual(['/api/v1/import/sources/s1/test']);
  expect(screen.queryByRole('button', { name: 'Speichern und prüfen' })).toBeNull();
});

it('offers no credential replacement for a website without a login', async () => {
  sources = [source('website', { auth_type: 'none' })];
  render(<WebsiteConnectionsTab />);
  await screen.findByRole('button', { name: 'Wiki löschen' });
  expect(screen.queryByRole('button', { name: /Zugangsdaten/ })).toBeNull();
});

it('waits for the test cooldown before new credentials can be saved and tested', async () => {
  sources = [source('website')];
  render(<WebsiteConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Verbindung prüfen' }));
  await screen.findByText('Verbindung erfolgreich');
  fireEvent.click(screen.getByRole('button', { name: 'Zugangsdaten von Wiki ersetzen' }));
  fireEvent.change(screen.getByLabelText(/^Token/), { target: { value: 'neu' } });
  expect((screen.getByRole('button', { name: /^Speichern und prüfen \(\d+ s\)$/ }) as HTMLButtonElement).disabled).toBe(true);
});

it.each([
  { Tab: ConfluenceConnectionsTab, kind: 'confluence' as const, change: 'Zugangsdaten von Wiki ersetzen' },
  { Tab: WebsiteConnectionsTab, kind: 'website' as const, change: 'Zugangsdaten von Wiki ersetzen' },
  { Tab: ApiConnectionsTab, kind: 'api' as const, change: 'Wiki bearbeiten' },
])('does not let a $kind connection be changed while it is being tested', async ({ Tab, kind, change }) => {
  sources = [source(kind)];
  let finish: (result: unknown) => void = () => {};
  runTest = () => new Promise(resolve => { finish = resolve; });
  render(<Tab />);
  const button = await screen.findByRole('button', { name: change }) as HTMLButtonElement;
  expect(button.disabled).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung prüfen' }));
  expect(button.disabled).toBe(true);
  await act(async () => { finish({ ok: true, detail: null, server_kind: kind }); });
  expect(button.disabled).toBe(false);
});

it.each([
  { Tab: ConfluenceConnectionsTab, kind: 'confluence' as const },
  { Tab: WebsiteConnectionsTab, kind: 'website' as const },
  { Tab: ApiConnectionsTab, kind: 'api' as const },
])('names the configured imports a deleted $kind connection takes with it', async ({ Tab, kind }) => {
  sources = [source(kind)];
  syncs = [sync('A', true), sync('B', false), sync('C', true, 'other')];
  render(<Tab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Wiki löschen' }));
  expect(screen.getByText('Mit der Verbindung werden 2 eingerichtete Importe samt Zeitplänen gelöscht (davon automatisch: 1).')).toBeTruthy();
  const confirm = screen.getByRole('button', { name: 'Verbindung löschen' }) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);
  fireEvent.click(screen.getByRole('checkbox', { name: 'Ja, auch die eingerichteten Importe löschen' }));
  fireEvent.click(confirm);
  await waitFor(() => expect(deletions()).toHaveLength(1));
});

it('deletes a connection without imports after the plain confirmation', async () => {
  sources = [source('website')];
  render(<WebsiteConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Wiki löschen' }));
  expect(screen.queryByRole('checkbox')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung löschen' }));
  await waitFor(() => expect(deletions()).toHaveLength(1));
});

it.each([
  { Tab: ConfluenceConnectionsTab, kind: 'Confluence', secret: /^Persönlicher Zugriffstoken/ },
  { Tab: WebsiteConnectionsTab, kind: 'website', secret: null },
])('keeps the next $kind setup dialog open when the test of a closed one finishes late', async ({ Tab, secret }) => {
  let finish: (result: unknown) => void = () => {};
  runTest = () => new Promise(resolve => { finish = resolve; });
  render(<Tab />);
  const open = async () => { fireEvent.click((await screen.findAllByRole('button', { name: 'Verbindung hinzufügen' }))[0]); };
  const url = () => screen.queryByLabelText(/^Basis-URL/) as HTMLInputElement | null;
  await open();
  fireEvent.change(url()!, { target: { value: 'https://one.example' } });
  if (secret) fireEvent.change(screen.getByLabelText(secret), { target: { value: 'x' } });
  fireEvent.submit(url()!.closest('form')!);
  await screen.findByRole('status');
  fireEvent.click(screen.getByRole('button', { name: 'Dialog schließen' }));
  await waitFor(() => expect(url()).toBeNull());
  await open();
  fireEvent.change(url()!, { target: { value: 'https://two.example' } });
  await act(async () => { finish({ ok: true, detail: null, server_kind: 'website' }); });
  expect(url()?.value).toBe('https://two.example');
});
