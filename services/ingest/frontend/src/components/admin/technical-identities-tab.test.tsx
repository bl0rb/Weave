// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiFetch, apiJson } from '@/lib/api';
import { TechnicalIdentitiesTab } from './technical-identities-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);

const savedIdentity = {
  id: 'ident-1',
  name: 'n8n-Integration',
  description: 'Standalone n8n-Anbindung.',
  allowed_collections: ['handbuch'],
  enabled: true,
  token_prefix: 'wti_abcd12',
  created_at: '2026-09-04T08:00:00Z',
  updated_at: '2026-09-04T08:00:00Z',
  last_used_at: null,
  expires_at: null,
  revoked_at: null,
  created_by: 'admin-1',
};

const createdResponse = { ...savedIdentity, token: 'wti_freshraw-token-value' };

const AUDIT_PATH = '/api/v1/auth/admin/technical-identities/ident-1/audit';
const CERTS_PATH = '/api/v1/auth/admin/client-certificates';
const certificate = {
  id: 'cert-1',
  name: 'Agent-Zertifikat',
  description: null,
  fingerprint_sha256: 'ab'.repeat(32),
  subject: 'CN=agent',
  issuer: 'CN=agent',
  serial_number: '01',
  not_before: '2026-01-01T00:00:00Z',
  not_after: '2099-01-01T00:00:00Z',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  created_by: 'admin-1',
  in_use_by: [],
};

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/admin/technical-identities' && init?.method === 'POST') return createdResponse;
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [{ collection_id: 'area-1', slug: 'handbuch', name: 'Handbuch', description: null, visibility: 'public', grants: [], can_manage: true }] };
    if (String(path).endsWith('/rotate')) return { ...savedIdentity, token: 'wti_rotated-raw-token' };
    if (String(path).endsWith('/audit')) return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  fetcher.mockResolvedValue({ ok: true } as Response);
});

afterEach(cleanup);

it('shows that a new identity has no knowledge access by default', async () => {
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  expect(screen.getByText(/erhält KEINEN Wissenszugriff/)).toBeTruthy();
});

it('creates an identity with selected collections and shows the token once', async () => {
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));

  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'n8n-Integration' } });
  fireEvent.click(screen.getByRole('checkbox', { name: 'handbuch' }));
  fireEvent.click(screen.getByRole('button', { name: 'Identität speichern' }));

  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const mutation = json.mock.calls.find(([, init]) => init?.method === 'POST');
  const body = JSON.parse(mutation?.[1]?.body as string);
  expect(body.name).toBe('n8n-Integration');
  expect(body.allowed_collections).toEqual(['handbuch']);

  expect(await screen.findByText('wti_freshraw-token-value')).toBeTruthy();
  expect(screen.getByText(/wird nur jetzt angezeigt/)).toBeTruthy();
});

it('revokes an identity only after confirmation', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'n8n-Integration widerrufen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Identität widerrufen' }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith(
    '/api/v1/auth/admin/technical-identities/ident-1/revoke',
    { method: 'POST' },
  ));
});

it('rotates the token and shows the new raw value once', async () => {
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [] };
    if (String(path).endsWith('/rotate') && init?.method === 'POST') return { ...savedIdentity, token: 'wti_rotated-raw-token' };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'n8n-Integration rotieren' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Token erneuern' }));
  expect(await screen.findByText('wti_rotated-raw-token')).toBeTruthy();
});

it('does not rotate the token before confirmation', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'n8n-Integration rotieren' }));
  expect(json.mock.calls.some(([path]) => String(path).endsWith('/rotate'))).toBe(false);
});

it('shows the certificate picker only for the mTLS modes and sends mode and certificate', async () => {
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'MCP-Agent' } });

  const mode = screen.getByRole('combobox', { name: /^Authentifizierung/ });
  expect(screen.queryByRole('combobox', { name: /^Client-Zertifikat/ })).toBeNull();

  fireEvent.change(mode, { target: { value: 'bearer_mtls' } });
  const picker = screen.getByRole('combobox', { name: /^Client-Zertifikat/ });
  // No certificate selected yet: saving stays disabled.
  expect((screen.getByRole('button', { name: 'Identität speichern' }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(picker, { target: { value: 'cert-1' } });
  fireEvent.click(screen.getByRole('button', { name: 'Identität speichern' }));

  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.auth_mode).toBe('bearer_mtls');
  expect(body.client_certificate_id).toBe('cert-1');

  fireEvent.click(await screen.findByRole('button', { name: 'Verstanden' }));
});

it('creates bearer connections by default without a certificate', async () => {
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'n8n' } });
  fireEvent.click(screen.getByRole('button', { name: 'Identität speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body.auth_mode).toBe('bearer');
  expect(body.client_certificate_id).toBeNull();
});

it('switches an existing connection to mTLS only', async () => {
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [] };
    if (path === '/api/v1/auth/admin/technical-identities/ident-1' && init?.method === 'PUT') {
      return { ...savedIdentity, auth_mode: 'mtls', client_certificate_id: 'cert-1' };
    }
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Bearer')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Authentifizierung von n8n-Integration bearbeiten' }));
  fireEvent.change(screen.getByRole('combobox', { name: /^Authentifizierung/ }), { target: { value: 'mtls' } });
  fireEvent.change(screen.getByRole('combobox', { name: /^Client-Zertifikat/ }), { target: { value: 'cert-1' } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'PUT')?.[1]?.body as string);
  expect(body).toEqual({ auth_mode: 'mtls', client_certificate_id: 'cert-1' });
  expect(await screen.findByText('Authentifizierung gespeichert.')).toBeTruthy();
});

it('changes the knowledge spaces of an existing identity, including one no longer listed', async () => {
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [{ ...savedIdentity, allowed_collections: ['handbuch', 'geloescht'] }] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [{ slug: 'handbuch', name: 'Handbuch' }, { slug: 'vertrieb', name: 'Vertrieb' }] };
    if (path === '/api/v1/auth/admin/technical-identities/ident-1' && init?.method === 'PUT') return savedIdentity;
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Wissensbereiche von n8n-Integration bearbeiten' }));
  expect((screen.getByRole('checkbox', { name: 'handbuch' }) as HTMLInputElement).checked).toBe(true);
  expect((screen.getByRole('checkbox', { name: 'vertrieb' }) as HTMLInputElement).checked).toBe(false);
  fireEvent.click(screen.getByRole('checkbox', { name: 'geloescht' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'vertrieb' }));
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect(await screen.findByText(/^Wissensbereiche gespeichert/)).toBeTruthy();
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'PUT')?.[1]?.body as string);
  expect(body).toEqual({ allowed_collections: ['handbuch', 'vertrieb'] });
});

it('does not offer knowledge spaces for a revoked identity', async () => {
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [{ ...savedIdentity, revoked_at: '2026-09-05T08:00:00Z' }] };
    return { items: [] };
  });
  render(<TechnicalIdentitiesTab />);
  await screen.findByText('n8n-Integration');
  expect(screen.queryByRole('button', { name: 'Wissensbereiche von n8n-Integration bearbeiten' })).toBeNull();
});

const IDENTITY_PATH = '/api/v1/auth/admin/technical-identities';
const BOTS_PATH = '/api/v1/auth/admin/bots';
const bots = [
  { id: 'service-bot', name: 'Service-Bot', source: 'managed' },
  { id: 'yaml-bot', name: 'YAML-Bot', source: 'runtime' },
];

/** One existing identity; `botList` is the answer of the bot endpoint or an Error it fails with. */
function mockIdentity(extra: Record<string, unknown>, botList: unknown[] | Error = bots) {
  json.mockImplementation(async (path, init) => {
    if (path === IDENTITY_PATH && init?.method === 'POST') return createdResponse;
    if (path === IDENTITY_PATH) return { items: [{ ...savedIdentity, ...extra }] };
    if (path === `${IDENTITY_PATH}/ident-1` && init?.method === 'PUT') return savedIdentity;
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [{ slug: 'handbuch', name: 'Handbuch' }] };
    if (path === BOTS_PATH) {
      if (botList instanceof Error) throw botList;
      return { items: botList };
    }
    throw new Error(`unexpected request: ${path}`);
  });
}

const sentBody = (method: string) => JSON.parse(json.mock.calls.find(([, init]) => init?.method === method)?.[1]?.body as string);
const checkbox = (name: string) => screen.getByRole('checkbox', { name }) as HTMLInputElement;
const openPermissions = async () => fireEvent.click(await screen.findByRole('button', { name: 'Berechtigungen und Bots von n8n-Integration bearbeiten' }));

it('creates an identity with search only and no bots by default', async () => {
  mockIdentity({});
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  expect(checkbox('Suche').checked).toBe(true);
  for (const name of ['Chat', 'Dokumente lesen', 'Dokumente hochladen', 'Benchmark-Läufe']) expect(checkbox(name).checked).toBe(false);
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'n8n' } });
  fireEvent.click(screen.getByRole('button', { name: 'Identität speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  expect(sentBody('POST')).toMatchObject({ scopes: ['search'], allowed_bots: [] });
});

it('creates an identity with chat and the chosen bots, YAML bots included', async () => {
  mockIdentity({});
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'Cognigy' } });
  expect(screen.getByText(/^Wirkt erst mit der Berechtigung „Chat“/)).toBeTruthy();
  fireEvent.click(checkbox('Chat'));
  expect(screen.queryByText(/^Wirkt erst mit der Berechtigung „Chat“/)).toBeNull();
  expect(screen.getByText('Ohne ausgewählten Bot kann die Identität nicht chatten.')).toBeTruthy();
  fireEvent.click(checkbox('YAML-Bot (yaml-bot)'));
  expect(screen.queryByText('Ohne ausgewählten Bot kann die Identität nicht chatten.')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Identität speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  expect(sentBody('POST')).toMatchObject({ scopes: ['search', 'chat'], allowed_bots: ['yaml-bot'] });
});

it('shows the permissions and bots of an identity', async () => {
  mockIdentity({ scopes: ['chat', 'documents:read'], allowed_bots: ['service-bot', 'geloescht'] });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Berechtigungen: Chat, Dokumente lesen')).toBeTruthy();
  expect(await screen.findByText('Bots: Service-Bot, geloescht')).toBeTruthy();
});

it('reads an identity of an older backend as search only without bots', async () => {
  mockIdentity({});
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Berechtigungen: Suche')).toBeTruthy();
  expect(screen.queryByText(/^Bots/)).toBeNull();
  await openPermissions();
  expect(checkbox('Suche').checked).toBe(true);
  expect(checkbox('Chat').checked).toBe(false);
});

it('shows an identity without any permission as such', async () => {
  mockIdentity({ scopes: [], allowed_bots: [] });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Berechtigungen: keine')).toBeTruthy();
});

it('changes permissions and bots of an existing identity, including a bot no longer listed', async () => {
  mockIdentity({ scopes: ['search', 'chat'], allowed_bots: ['service-bot', 'geloescht'] });
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  expect((await screen.findByRole('checkbox', { name: 'Service-Bot (service-bot)' }) as HTMLInputElement).checked).toBe(true);
  expect(checkbox('YAML-Bot (yaml-bot)').checked).toBe(false);
  expect(checkbox('geloescht').checked).toBe(true);
  fireEvent.click(checkbox('geloescht'));
  fireEvent.click(checkbox('YAML-Bot (yaml-bot)'));
  fireEvent.click(checkbox('Suche'));
  fireEvent.click(checkbox('Dokumente hochladen'));
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect(await screen.findByText(/^Berechtigungen und Bots gespeichert/)).toBeTruthy();
  expect(sentBody('PUT')).toEqual({ scopes: ['chat', 'documents:write'], allowed_bots: ['service-bot', 'yaml-bot'] });
});

it('grants and shows the benchmark permission with its hint', async () => {
  mockIdentity({ scopes: ['search', 'chat'], allowed_bots: ['service-bot'] });
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  const benchmark = checkbox('Benchmark-Läufe');
  expect(benchmark.checked).toBe(false);
  expect(document.getElementById(benchmark.getAttribute('aria-describedby') ?? '')?.textContent).toMatch(/^Darf Such- und Chat-Anfragen als Benchmark-Lauf kennzeichnen\./);
  fireEvent.click(benchmark);
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await screen.findByText(/^Berechtigungen und Bots gespeichert/);
  expect(sentBody('PUT')).toEqual({ scopes: ['search', 'chat', 'benchmark'], allowed_bots: ['service-bot'] });
});

it('lists the benchmark permission of an identity', async () => {
  mockIdentity({ scopes: ['search', 'benchmark'], allowed_bots: [] });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Berechtigungen: Suche, Benchmark-Läufe')).toBeTruthy();
});

it('keeps the bot selection when the chat permission is removed, and says that it has no effect', async () => {
  mockIdentity({ scopes: ['search', 'chat'], allowed_bots: ['service-bot'] });
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  fireEvent.click(checkbox('Chat'));
  expect(screen.getByText(/^Wirkt erst mit der Berechtigung „Chat“/)).toBeTruthy();
  expect((await screen.findByRole('checkbox', { name: 'Service-Bot (service-bot)' }) as HTMLInputElement).checked).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await screen.findByText(/^Berechtigungen und Bots gespeichert/);
  expect(sentBody('PUT')).toEqual({ scopes: ['search'], allowed_bots: ['service-bot'] });
});

it('lists bots granted without the chat permission as having no effect', async () => {
  mockIdentity({ scopes: ['search'], allowed_bots: ['service-bot'] });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Bots (ohne Berechtigung „Chat“ wirkungslos): Service-Bot')).toBeTruthy();
});

it('stays usable when the bot list fails, with the granted bots still removable', async () => {
  mockIdentity({ scopes: ['chat'], allowed_bots: ['service-bot'] }, new Error('Bot-Dienst weg'));
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Bots: service-bot')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  await openPermissions();
  expect((await screen.findByRole('alert')).textContent).toContain('Bot-Dienst weg');
  fireEvent.click(checkbox('service-bot'));
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await screen.findByText(/^Berechtigungen und Bots gespeichert/);
  expect(sentBody('PUT')).toEqual({ scopes: ['chat'], allowed_bots: [] });
});

it('does not wait for a slow bot list', async () => {
  mockIdentity({ scopes: ['chat'], allowed_bots: ['service-bot'] });
  const answer = json.getMockImplementation()!;
  json.mockImplementation((path, init) => path === BOTS_PATH ? new Promise(() => {}) : answer(path, init));
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  expect(screen.getByText('Bots werden geladen…')).toBeTruthy();
  expect(checkbox('service-bot').checked).toBe(true);
});

it('says when there are no bots to choose from', async () => {
  mockIdentity({ scopes: ['chat'] }, []);
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  expect(await screen.findByText('Noch keine Bots verfügbar.')).toBeTruthy();
});

it('keeps the dialog open with the error of a rejected change', async () => {
  mockIdentity({ scopes: ['chat'], allowed_bots: [] });
  const answer = json.getMockImplementation()!;
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'PUT') throw new Error('Unbekannte Bots: service-bot');
    return answer(path, init);
  });
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Service-Bot (service-bot)' }));
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect((await screen.findByRole('alert')).textContent).toBe('Unbekannte Bots: service-bot');
  expect(checkbox('Service-Bot (service-bot)').checked).toBe(true);
});

it('explains each permission, the review of uploads and the "Nur im Chat" limit', async () => {
  mockIdentity({});
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Identität anlegen' }));
  const hint = (name: string) => document.getElementById(checkbox(name).getAttribute('aria-describedby')!)?.textContent;
  for (const name of ['Suche', 'Chat', 'Dokumente lesen']) expect(hint(name)).toBeTruthy();
  expect(hint('Dokumente hochladen')).toContain('normale Prüfung und Freigabe');
  expect(screen.getByText(/„Nur im Chat“ bleiben für technische Identitäten immer unlesbar/)).toBeTruthy();
});

it('warns that chat, documents and benchmark runs need bearer authentication', async () => {
  mockIdentity({ scopes: ['search', 'chat'], auth_mode: 'bearer_mtls', client_certificate_id: 'cert-1' });
  render(<TechnicalIdentitiesTab />);
  await openPermissions();
  expect(screen.getByText(/^Chat, Dokumente und Benchmark-Läufe funktionieren nur mit/)).toBeTruthy();
  fireEvent.click(checkbox('Chat'));
  expect(screen.queryByText(/^Chat, Dokumente und Benchmark-Läufe funktionieren nur mit/)).toBeNull();
  fireEvent.click(checkbox('Benchmark-Läufe'));
  expect(screen.getByText(/^Chat, Dokumente und Benchmark-Läufe funktionieren nur mit/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Abbrechen' }));

  fireEvent.click(screen.getByRole('button', { name: 'Authentifizierung von n8n-Integration bearbeiten' }));
  expect(screen.getByText(/^Chat, Dokumente und Benchmark-Läufe funktionieren nur mit/)).toBeTruthy();
  fireEvent.change(screen.getByRole('combobox', { name: /^Authentifizierung/ }), { target: { value: 'bearer' } });
  expect(screen.queryByText(/^Chat, Dokumente und Benchmark-Läufe funktionieren nur mit/)).toBeNull();
});

it('does not offer permissions for a revoked identity', async () => {
  mockIdentity({ revoked_at: '2026-09-05T08:00:00Z' });
  render(<TechnicalIdentitiesTab />);
  await screen.findByText('n8n-Integration');
  expect(screen.queryByRole('button', { name: 'Berechtigungen und Bots von n8n-Integration bearbeiten' })).toBeNull();
});

const openSearch = async () => fireEvent.click(await screen.findByRole('button', { name: 'Such-Vorgaben und Limit von n8n-Integration bearbeiten' }));
const numberInput = (name: RegExp) => screen.getByRole('spinbutton', { name }) as HTMLInputElement;
const select = (name: RegExp) => screen.getByRole('combobox', { name }) as HTMLSelectElement;
const textInput = (name: RegExp) => screen.getByRole('textbox', { name }) as HTMLInputElement | HTMLTextAreaElement;
const saveSearch = async () => {
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect(await screen.findByText(/^Such-Vorgaben und Limit gespeichert/)).toBeTruthy();
};

it('saves only the search settings that are set', async () => {
  mockIdentity({ search_defaults: {}, rate_limit_per_minute: null, log_search_questions: false });
  render(<TechnicalIdentitiesTab />);
  await openSearch();
  fireEvent.change(numberInput(/^Anfragen pro Minute/), { target: { value: '600' } });
  fireEvent.change(select(/^Höchste Einstufung/), { target: { value: 'public' } });
  fireEvent.change(numberInput(/^Treffer \(final_k\)/), { target: { value: '5' } });
  fireEvent.change(numberInput(/^Mindestwert/), { target: { value: '0' } });
  fireEvent.change(select(/^Nur ein Treffer je Dokument/), { target: { value: 'document' } });
  fireEvent.change(select(/^Passender Ausschnitt/), { target: { value: 'false' } });
  fireEvent.change(textInput(/^Tags/), { target: { value: ' Vertrieb, Nord \n\nFAQ\n' } });
  fireEvent.change(textInput(/^Sprache/), { target: { value: ' de ' } });
  await saveSearch();
  expect(sentBody('PUT')).toEqual({
    search_defaults: {
      final_k: 5, min_score: 0, dedupe: 'document', snippet: false,
      filters: { tags: ['Vertrieb, Nord', 'FAQ'], language: 'de', max_classification: 'public' },
    },
    rate_limit_per_minute: 600,
    log_search_questions: false,
  });
});

it('shows the stored search settings and clears them', async () => {
  mockIdentity({
    search_defaults: {
      top_k: 30, final_k: 5, rerank: true, min_score: 0.35, mode: 'hybrid', semantic_weight: 0.7, dedupe: 'document',
      max_chars_per_hit: 600, snippet: true, timeout_ms: 800,
      filters: { tags: ['a, b', 'c'], document_type: 'vorlage', language: 'de', source: 'handbuch.pdf', max_classification: 'internal' },
    },
    rate_limit_per_minute: 600,
    log_search_questions: true,
  });
  render(<TechnicalIdentitiesTab />);
  expect(await screen.findByText('Limit: 600 Anfragen pro Minute')).toBeTruthy();
  expect(screen.getByText(/^Such-Vorgaben: top_k, .*, timeout_ms, tags, document_type, language, source, max_classification$/)).toBeTruthy();
  expect(screen.getByText('Fragen ohne Treffer werden gespeichert')).toBeTruthy();
  await openSearch();
  const numbers = screen.getAllByRole('spinbutton') as HTMLInputElement[];
  const selects = screen.getAllByRole('combobox') as HTMLSelectElement[];
  expect(numbers.map(input => input.value)).toEqual(['600', '30', '5', '0.35', '0.7', '600', '800']);
  expect(selects.map(input => input.value)).toEqual(['internal', 'true', 'hybrid', 'document', 'true']);
  const texts = [/^Tags/, /^Dokumenttyp/, /^Sprache/, /^Quelle/].map(textInput);
  expect(texts.map(input => input.value)).toEqual(['a, b\nc', 'vorlage', 'de', 'handbuch.pdf']);
  expect(checkbox('Fragen ohne Treffer speichern').checked).toBe(true);
  for (const input of [...numbers, ...selects, ...texts]) fireEvent.change(input, { target: { value: '' } });
  fireEvent.click(checkbox('Fragen ohne Treffer speichern'));
  await saveSearch();
  expect(sentBody('PUT')).toEqual({ search_defaults: {}, rate_limit_per_minute: null, log_search_questions: false });
});

it('drops search values that make no sense together', async () => {
  mockIdentity({ search_defaults: { min_score: 0.4, semantic_weight: 0.6 } });
  render(<TechnicalIdentitiesTab />);
  await openSearch();
  fireEvent.change(select(/^Reranking/), { target: { value: 'false' } });
  fireEvent.change(select(/^Suchweise/), { target: { value: 'lexical' } });
  expect([numberInput(/^Mindestwert/).disabled, numberInput(/^Anteil der Bedeutung/).disabled]).toEqual([true, true]);
  expect(screen.getByText('Nur mit Reranking möglich.')).toBeTruthy();
  await saveSearch();
  expect(sentBody('PUT').search_defaults).toEqual({ rerank: false, mode: 'lexical' });
});

it('does not send more hits than candidates', async () => {
  mockIdentity({ search_defaults: { top_k: 4, final_k: 5 } });
  render(<TechnicalIdentitiesTab />);
  await openSearch();
  expect(numberInput(/^Treffer \(final_k\)/).validity.rangeOverflow).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect(json.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(false);
});

it('says that the search settings are for Weave-API only and what storing questions means', async () => {
  mockIdentity({ search_defaults: {}, log_search_questions: false, auth_mode: 'mtls', client_certificate_id: 'cert-1' });
  render(<TechnicalIdentitiesTab />);
  await openSearch();
  expect(screen.getByText(/gelten nur für Weave-API .* Für Weave-Tools, also MCP und die Tool-REST-API, gelten sie nicht/)).toBeTruthy();
  expect(screen.getByText(/haben diese Einstellungen keine Wirkung/)).toBeTruthy();
  const log = checkbox('Fragen ohne Treffer speichern');
  expect(log.checked).toBe(false);
  expect(document.getElementById(log.getAttribute('aria-describedby')!)?.textContent).toMatch(/Standardmäßig aus.*nichts gefunden.*maskiert.*30 Tage/);
});

it('keeps the search dialog open with the error of a rejected change', async () => {
  mockIdentity({ search_defaults: {} });
  const answer = json.getMockImplementation()!;
  json.mockImplementation(async (path, init) => {
    if (init?.method === 'PUT') throw new Error('abgelehnt');
    return answer(path, init);
  });
  render(<TechnicalIdentitiesTab />);
  await openSearch();
  fireEvent.change(numberInput(/^Anfragen pro Minute/), { target: { value: '90' } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect((await screen.findByRole('alert')).textContent).toBe('abgelehnt');
  expect(numberInput(/^Anfragen pro Minute/).value).toBe('90');
});

it('offers search settings neither for a revoked identity nor with an older backend', async () => {
  mockIdentity({});
  const { unmount } = render(<TechnicalIdentitiesTab />);
  await screen.findByText('n8n-Integration');
  expect(screen.queryByRole('button', { name: /^Such-Vorgaben/ })).toBeNull();
  unmount();
  mockIdentity({ search_defaults: {}, revoked_at: '2026-09-05T08:00:00Z' });
  render(<TechnicalIdentitiesTab />);
  await screen.findByText('n8n-Integration');
  expect(screen.queryByRole('button', { name: /^Such-Vorgaben/ })).toBeNull();
});

it('shows how often access was denied and filters the audit history', async () => {
  const revoked = { id: 'a1', event: 'revoked', actor: 'admin', details: {}, created_at: '2026-12-22T09:00:00Z' };
  const denied = {
    id: 'a2', event: 'introspected_denied', actor: null, created_at: '2026-12-22T10:05:00Z',
    details: { revoked: true, count: 50, last_seen_at: '2026-12-22T10:54:00Z' },
  };
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === '/api/v1/collections') return { items: [] };
    if (path === `${AUDIT_PATH}?events=all&limit=200`) return { items: Array.from({ length: 200 }, (_, index) => ({ ...denied, id: `d${index}` })) };
    if (path === `${AUDIT_PATH}?events=administration&limit=200`) return { items: [revoked] };
    if (path === `${AUDIT_PATH}?events=denied&limit=200`) return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Audit-Verlauf von n8n-Integration anzeigen' }));
  expect((await screen.findAllByText(/50 Versuche, zuletzt .*22\.12\.2026/)).length).toBe(200);
  expect(screen.getByText('Angezeigt werden die neuesten 200 Einträge.')).toBeTruthy();

  const filter = screen.getByRole('combobox', { name: 'Audit-Einträge' });
  fireEvent.change(filter, { target: { value: 'administration' } });
  expect(await screen.findByText('revoked')).toBeTruthy();
  expect(screen.queryByText(/Versuche/)).toBeNull();
  expect(screen.queryByText(/Angezeigt werden/)).toBeNull();
  fireEvent.change(filter, { target: { value: 'denied' } });
  expect(await screen.findByText('Noch keine Audit-Einträge.')).toBeTruthy();
  expect(screen.getByRole('combobox', { name: 'Audit-Einträge' })).toBeTruthy();
});

it('shows a failed audit request as an error, without entries of the previous filter', async () => {
  const revoked = { id: 'a1', event: 'revoked', actor: 'admin', details: {}, created_at: '2026-12-22T09:00:00Z' };
  json.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/technical-identities') return { items: [savedIdentity] };
    if (path === CERTS_PATH) return { items: [certificate] };
    if (path === `${AUDIT_PATH}?events=all&limit=200`) return { items: [revoked] };
    if (path === `${AUDIT_PATH}?events=denied&limit=200`) throw new Error('Audit nicht ladbar');
    return { items: [] };
  });
  render(<TechnicalIdentitiesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Audit-Verlauf von n8n-Integration anzeigen' }));
  expect(await screen.findByText('revoked')).toBeTruthy();

  fireEvent.change(screen.getByRole('combobox', { name: 'Audit-Einträge' }), { target: { value: 'denied' } });
  expect(screen.queryByText('revoked')).toBeNull();
  expect(await screen.findByText('Audit nicht ladbar')).toBeTruthy();
  expect(screen.queryByText('Noch keine Audit-Einträge.')).toBeNull();
});
