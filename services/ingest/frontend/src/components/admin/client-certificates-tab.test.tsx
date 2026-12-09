// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiFetch, apiJson } from '@/lib/api';
import { ClientCertificatesTab } from './client-certificates-tab';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));

const json = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);
const PATH = '/api/v1/auth/admin/client-certificates';
const DAY = 24 * 60 * 60 * 1000;

function certificate(overrides: Record<string, unknown> = {}) {
  return {
    id: 'cert-1',
    name: 'Agent-Zertifikat',
    description: null,
    fingerprint_sha256: '0123456789abcdef'.repeat(4),
    subject: 'CN=agent.example.org',
    issuer: 'CN=Example CA',
    serial_number: '1f',
    not_before: '2026-01-01T00:00:00Z',
    not_after: new Date(Date.now() + 365 * DAY).toISOString(),
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    created_by: 'admin-1',
    in_use_by: [],
    ...overrides,
  };
}

beforeEach(() => {
  json.mockReset();
  fetcher.mockReset();
});

afterEach(cleanup);

it('lists certificates with fingerprint, usage and expiry badges', async () => {
  json.mockResolvedValue({ items: [
    certificate(),
    certificate({ id: 'cert-2', name: 'Bald', not_after: new Date(Date.now() + 10 * DAY).toISOString(), in_use_by: [{ id: 'ti-1', name: 'n8n', auth_mode: 'mtls' }] }),
    certificate({ id: 'cert-3', name: 'Alt', not_after: new Date(Date.now() - DAY).toISOString() }),
  ] });
  render(<ClientCertificatesTab />);
  expect(await screen.findByText('Agent-Zertifikat')).toBeTruthy();
  expect(screen.getByText('Gültig')).toBeTruthy();
  expect(screen.getByText('Läuft bald ab')).toBeTruthy();
  expect(screen.getByText('Abgelaufen')).toBeTruthy();
  expect(screen.getAllByText('0123456789abcdef…')).toHaveLength(3);
  expect(screen.getByText('Verwendet von: n8n')).toBeTruthy();
});

it('uploads a pasted PEM certificate', async () => {
  json.mockImplementation(async (path, init) => {
    if (path === PATH && init?.method === 'POST') return certificate();
    if (path === PATH) return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<ClientCertificatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Zertifikat hochladen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'Agent' } });
  fireEvent.change(screen.getByRole('textbox', { name: /^Zertifikat \(PEM\)/ }), {
    target: { value: '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Zertifikat speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(true));
  const body = JSON.parse(json.mock.calls.find(([, init]) => init?.method === 'POST')?.[1]?.body as string);
  expect(body).toEqual({
    name: 'Agent', description: null, certificate_pem: '-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----',
  });
  expect(await screen.findByText('Zertifikat hochgeladen.')).toBeTruthy();
});

it('shows the server reason when an upload is rejected', async () => {
  json.mockImplementation(async (path, init) => {
    if (path === PATH && init?.method === 'POST') throw new ApiError(422, 'Die Eingabe enthält einen privaten Schlüssel.');
    if (path === PATH) return { items: [] };
    throw new Error(`unexpected request: ${path}`);
  });
  render(<ClientCertificatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Zertifikat hochladen' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Name/ }), { target: { value: 'Agent' } });
  fireEvent.change(screen.getByRole('textbox', { name: /^Zertifikat \(PEM\)/ }), { target: { value: 'key' } });
  fireEvent.click(screen.getByRole('button', { name: 'Zertifikat speichern' }));
  expect(await screen.findByText('Die Eingabe enthält einen privaten Schlüssel.')).toBeTruthy();
});

it('explains a refused delete of a certificate in use', async () => {
  json.mockResolvedValue({ items: [certificate({ in_use_by: [{ id: 'ti-1', name: 'n8n', auth_mode: 'bearer_mtls' }] })] });
  fetcher.mockResolvedValue(new Response(JSON.stringify({ detail: 'in use' }), { status: 409 }));
  render(<ClientCertificatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Agent-Zertifikat löschen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith(`${PATH}/cert-1`, { method: 'DELETE' }));
  expect(await screen.findByText(/noch einer Anbindung zugeordnet/)).toBeTruthy();
});

it('deletes an unused certificate after confirmation', async () => {
  json.mockResolvedValue({ items: [certificate()] });
  fetcher.mockResolvedValue({ ok: true } as Response);
  render(<ClientCertificatesTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Agent-Zertifikat löschen' }));
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Löschen' }));
  expect(await screen.findByText('Zertifikat gelöscht.')).toBeTruthy();
});
