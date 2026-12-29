// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import { VlConnectionsTab } from './vl-connections-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const api = vi.mocked(apiJson);
const BASE = '/api/v1/auth/admin/vl-connections';
let finishTest: () => void;

beforeEach(() => {
  let item = { id: 'one', name: 'Alt', base_url: 'https://alt.example', model: 'm', has_api_key: true, system_prompt: '', enabled: true, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z' };
  api.mockReset();
  api.mockImplementation(async (path, init) => {
    if (path === `${BASE}/one/test`) return new Promise(resolve => { finishTest = () => resolve({ ok: true }); });
    if (init?.body) item = { ...item, ...JSON.parse(init.body as string) };
    return path === BASE ? { items: [item] } : item;
  });
});
afterEach(cleanup);

async function changeAddress() {
  fireEvent.click(screen.getByRole('button', { name: 'Alt bearbeiten' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^Basis-URL/ }), { target: { value: 'https://neu.example' } });
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(screen.getByText('https://neu.example')).toBeTruthy());
}

it('drops a finished test result once the entry was edited', async () => {
  render(<VlConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Testen' }));
  await act(async () => finishTest());
  expect(screen.getByText('Verbindung erfolgreich')).toBeTruthy();

  await changeAddress();
  expect(screen.queryByText('Verbindung erfolgreich')).toBeNull();
});

it('ignores a test that was still running when the entry was edited', async () => {
  render(<VlConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Testen' }));
  await changeAddress();
  await act(async () => finishTest());
  expect(screen.queryByText('Verbindung erfolgreich')).toBeNull();
  expect((screen.getByRole('button', { name: 'Testen' }) as HTMLButtonElement).disabled).toBe(false);
});
