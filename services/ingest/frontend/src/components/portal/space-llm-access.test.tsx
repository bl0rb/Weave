// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiJson } from '@/lib/api';
import type { SpaceLlmAccess } from '@/lib/llm-access';
import { SpaceLlmAccessPanel } from './space-llm-access';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const json = vi.mocked(apiJson);
const PATH = '/api/v1/collections/c1/llm-access';

const none: SpaceLlmAccess = {
  collection_id: 'c1', effective: 'none',
  own: { configured: false, enabled: false, base_url: null, model: null, has_api_key: false, timeout_seconds: 60, temperature: null, problem: null },
  global_status: 'none', requested_by: null, requested_at: null, request_note: null, decided_by: null, decided_at: null, decision_note: null,
};
const own: SpaceLlmAccess = {
  ...none, effective: 'own',
  own: { configured: true, enabled: true, base_url: 'https://llm.example.com/v1', model: 'gpt-x', has_api_key: true, timeout_seconds: 30, temperature: null, problem: null },
};
let current: SpaceLlmAccess;

const calls = (method: string, suffix = '') => json.mock.calls.filter(([path, init]) => path === PATH + suffix && (init?.method ?? 'GET') === method);

beforeEach(() => {
  current = none;
  json.mockReset();
  json.mockImplementation(async (path, init) => {
    if (String(path).endsWith('/test')) return { ok: true, detail: 'Verbindung ok', latency_ms: 123 };
    if (init?.method === 'PUT') return own;
    if (init?.method === 'DELETE' && String(path).endsWith('global-request')) return { ...current, global_status: 'none' };
    if (init?.method === 'DELETE') return none;
    if (init?.method === 'POST') return { ...current, global_status: 'requested', requested_by: 'ada', requested_at: '2026-12-01T10:00:00Z' };
    return current;
  });
});
afterEach(cleanup);

it('saves the own access without a blank key and keeps a stored key', async () => {
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  expect(await screen.findByText(/nicht beantwortet, bis du/)).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: 'https://llm.example.com/v1' } });
  fireEvent.change(screen.getByLabelText(/^Modell/), { target: { value: 'gpt-x' } });
  fireEvent.change(screen.getByLabelText(/^API-Schlüssel/), { target: { value: '   ' } });
  expect(screen.queryByRole('button', { name: 'Verbindung testen' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await waitFor(() => expect(calls('PUT')).toHaveLength(1));
  const body = JSON.parse(calls('PUT')[0][1]?.body as string);
  expect(body).toEqual({ enabled: true, base_url: 'https://llm.example.com/v1', model: 'gpt-x', timeout_seconds: 60, temperature: null });
  expect(await screen.findByText('Der eigene Zugang ist gespeichert.')).toBeTruthy();
});

it('tests a saved access and removes it only after confirmation', async () => {
  current = own;
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  expect(await screen.findByPlaceholderText('Ein Schlüssel ist gespeichert')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Verbindung testen' }));
  expect(await screen.findByText(/Verbindung ok · 123 ms/)).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Zugang entfernen' }));
  expect(calls('DELETE')).toHaveLength(0);
  fireEvent.click(screen.getAllByRole('button', { name: 'Zugang entfernen' })[1]);
  await waitFor(() => expect(calls('DELETE')).toHaveLength(1));
});

it('says why an own access is not used', async () => {
  current = { ...own, effective: 'none', own: { ...own.own, problem: 'Gespeicherter API-Key kann nicht entschlüsselt werden' } };
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  expect(await screen.findByText(/nicht nutzbar: Gespeicherter API-Key kann nicht entschlüsselt werden/)).toBeTruthy();
});

it('requests the global access with a note and withdraws the request', async () => {
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  fireEvent.change(await screen.findByLabelText(/^Anmerkung für die Admins/), { target: { value: 'Für das Handbuch' } });
  fireEvent.click(screen.getByRole('button', { name: 'Genehmigung beantragen' }));
  await waitFor(() => expect(calls('POST', '/global-request')).toHaveLength(1));
  expect(JSON.parse(calls('POST', '/global-request')[0][1]?.body as string)).toEqual({ note: 'Für das Handbuch' });
  fireEvent.click(await screen.findByRole('button', { name: 'Antrag zurückziehen' }));
  await waitFor(() => expect(calls('DELETE', '/global-request')).toHaveLength(1));
});

it('keeps unsaved input of the own access when the global access is requested', async () => {
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  fireEvent.change(await screen.findByLabelText(/^Adresse/), { target: { value: 'https://llm.example.com/v1' } });
  fireEvent.change(screen.getByLabelText(/^API-Schlüssel/), { target: { value: 'typed' } });
  fireEvent.click(screen.getByRole('button', { name: 'Genehmigung beantragen' }));
  expect(await screen.findByRole('button', { name: 'Antrag zurückziehen' })).toBeTruthy();
  expect((screen.getByLabelText(/^Adresse/) as HTMLInputElement).value).toBe('https://llm.example.com/v1');
  expect((screen.getByLabelText(/^API-Schlüssel/) as HTMLInputElement).value).toBe('typed');
});

it('drops the last success message when the next action fails', async () => {
  current = own;
  render(<SpaceLlmAccessPanel collectionId="c1" />);
  fireEvent.click(await screen.findByRole('button', { name: 'Speichern' }));
  expect(await screen.findByText('Der eigene Zugang ist gespeichert.')).toBeTruthy();
  json.mockRejectedValue(new ApiError(422, 'Ein eigener LLM-Zugang braucht eine https-Adresse'));
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  expect(await screen.findByText(/braucht eine https-Adresse/)).toBeTruthy();
  expect(screen.queryByText('Der eigene Zugang ist gespeichert.')).toBeNull();
});
