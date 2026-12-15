// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiJson } from '@/lib/api';
import type { AdminSpaceLlmAccess } from '@/lib/llm-access';
import { LlmAccessTab } from './llm-access-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const json = vi.mocked(apiJson);
const PATH = '/api/v1/auth/admin/llm-access';

const space = (slug: string, name: string, patch: Partial<AdminSpaceLlmAccess> = {}): AdminSpaceLlmAccess => ({
  collection_id: `id-${slug}`, slug, name, effective: 'none', own: { configured: false, enabled: false, base_url: null, model: null, problem: null },
  global_status: 'none', requested_by: null, requested_at: null, request_note: null, decided_by: null, decided_at: null, decision_note: null, ...patch,
});
const items = [
  space('a', 'Alpha', { global_status: 'requested', requested_by: 'ada', requested_at: '2026-12-01T10:00:00Z', request_note: 'Bitte' }),
  space('b', 'Beta', { effective: 'global', global_status: 'approved', decided_by: 'root', decided_at: '2026-12-02T10:00:00Z' }),
  space('c', 'Gamma'),
  space('d', 'Delta', { effective: 'own', own: { configured: true, enabled: true, base_url: 'https://llm.example.com/v1', model: 'gpt-x', problem: null } }),
];
const decisions = () => json.mock.calls.filter(([path]) => path === `${PATH}/decision`).map(([, init]) => JSON.parse(init?.body as string));

beforeEach(() => {
  json.mockReset();
  json.mockImplementation(async path => path === PATH ? { items } : { items });
});
afterEach(cleanup);

it('shows the spaces and the count without access', async () => {
  render(<LlmAccessTab />);
  expect(await screen.findByText('2 Wissensbereiche haben keinen LLM-Zugang und werden im Chat nicht beantwortet.')).toBeTruthy();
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

it('shows a failed denial inside the dialog', async () => {
  render(<LlmAccessTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Alpha ablehnen' }));
  json.mockImplementation(async path => { if (path !== PATH) throw new ApiError(500, 'Kaputt'); return { items }; });
  const dialog = screen.getByText('Antrag für Alpha ablehnen').closest('div')!.parentElement!;
  fireEvent.click(within(dialog).getByRole('button', { name: 'Ablehnen' }));
  expect(await within(dialog).findByText('Kaputt')).toBeTruthy();
  expect(screen.getAllByText('Kaputt')).toHaveLength(1);
});

it('decides a large selection in parts and keeps the rest selected when one fails', async () => {
  let spaces = Array.from({ length: 1001 }, (_, index) => space(`s${index}`, `Bereich ${index}`));
  json.mockImplementation(async (path, init) => {
    if (path === PATH) return { items: spaces };
    const ids: string[] = JSON.parse(init?.body as string).collection_ids;
    if (decisions().length === 2) throw new ApiError(500, 'Kaputt');
    spaces = spaces.map(item => ids.includes(item.collection_id) ? { ...item, effective: 'global', global_status: 'approved' } : item);
    return { items: [] };
  });
  render(<LlmAccessTab />);
  fireEvent.click(await screen.findByLabelText('Alle Bereiche auswählen'));
  fireEvent.click(screen.getByText('Ausgewählte genehmigen'));
  expect(await screen.findByText('Kaputt')).toBeTruthy();
  expect(decisions().map(body => body.collection_ids.length)).toEqual([500, 500]);
  expect(screen.getByText(/^501 Wissensbereiche haben keinen LLM-Zugang/)).toBeTruthy();
  fireEvent.click(screen.getByText('Ausgewählte genehmigen'));
  await waitFor(() => expect(screen.queryByText(/haben keinen LLM-Zugang/)).toBeNull());
  expect(decisions().slice(2).map(body => body.collection_ids.length)).toEqual([500, 1]);
  expect(decisions()[2].collection_ids[0]).toBe('id-s500');
}, 60_000);
