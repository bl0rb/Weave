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
