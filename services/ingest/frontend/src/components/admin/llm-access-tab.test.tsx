// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import type { AdminSpaceLlmAccess } from '@/lib/llm-access';
import { LlmAccessTab } from './llm-access-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const json = vi.mocked(apiJson);
const PATH = '/api/v1/auth/admin/llm-access';

const space = (slug: string, name: string, patch: Partial<AdminSpaceLlmAccess> = {}): AdminSpaceLlmAccess => ({
  collection_id: `id-${slug}`, slug, name, effective: 'none', own: { configured: false, enabled: false, base_url: null, model: null },
  global_status: 'none', requested_by: null, requested_at: null, request_note: null, decided_by: null, decided_at: null, decision_note: null, ...patch,
});
const items = [
  space('a', 'Alpha', { global_status: 'requested', requested_by: 'ada', requested_at: '2026-12-01T10:00:00Z', request_note: 'Bitte' }),
  space('b', 'Beta', { effective: 'global', global_status: 'approved', decided_by: 'root', decided_at: '2026-12-02T10:00:00Z' }),
  space('c', 'Gamma'),
  space('d', 'Delta', { effective: 'own', own: { configured: true, enabled: true, base_url: 'https://llm.example.com/v1', model: 'gpt-x' } }),
];
const decisions = () => json.mock.calls.filter(([path]) => path === `${PATH}/decision`).map(([, init]) => JSON.parse(init?.body as string));

beforeEach(() => {
  json.mockReset();
  json.mockImplementation(async path => path === PATH ? { items } : { items });
});
afterEach(cleanup);

it('shows the spaces and the count without access', async () => {
  render(<LlmAccessTab />);
  expect(await screen.findByText(/2 Wissensbereiche haben keinen LLM-Zugang/)).toBeTruthy();
  expect(screen.getByText(/https:\/\/llm.example.com\/v1/)).toBeTruthy();
  expect(screen.getByText(/Beantragt · von ada/)).toBeTruthy();
});

it('filters open requests and spaces without access', async () => {
  render(<LlmAccessTab />);
  await screen.findByText('Alpha');
  fireEvent.change(screen.getByLabelText('Anzeigen'), { target: { value: 'requested' } });
  expect(screen.queryByText('Beta')).toBeNull();
  expect(screen.getByText('Alpha')).toBeTruthy();
  fireEvent.change(screen.getByLabelText('Anzeigen'), { target: { value: 'none' } });
  expect(screen.getByText('Gamma')).toBeTruthy();
  expect(screen.queryByText('Delta')).toBeNull();
});

it('approves several selected spaces at once', async () => {
  render(<LlmAccessTab />);
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Alpha auswählen' }));
  fireEvent.click(screen.getByRole('checkbox', { name: 'Gamma auswählen' }));
  fireEvent.click(screen.getByRole('button', { name: 'Ausgewählte genehmigen' }));
  await waitFor(() => expect(decisions()).toEqual([{ collection_ids: ['id-a', 'id-c'], approved: true }]));
});

it('denies a request with a note', async () => {
  render(<LlmAccessTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Alpha ablehnen' }));
  fireEvent.change(screen.getByLabelText(/^Anmerkung/), { target: { value: 'Nicht nötig' } });
  const dialog = screen.getByText('Antrag für Alpha ablehnen').closest('div')!.parentElement!;
  fireEvent.click(within(dialog).getByRole('button', { name: 'Ablehnen' }));
  await waitFor(() => expect(decisions()).toEqual([{ collection_ids: ['id-a'], approved: false, note: 'Nicht nötig' }]));
});

it('revokes only after confirmation', async () => {
  render(<LlmAccessTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Genehmigung für Beta widerrufen' }));
  expect(screen.getByText(/wirkt ab der nächsten Frage/)).toBeTruthy();
  expect(decisions()).toHaveLength(0);
  fireEvent.click(screen.getAllByRole('button', { name: 'Widerrufen' }).at(-1)!);
  await waitFor(() => expect(decisions()).toEqual([{ collection_ids: ['id-b'], approved: false }]));
});
