// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiFetch, apiJson } from '@/lib/api';
import { TeamsTab } from './teams-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn(), apiFetch: vi.fn() }));
const api = vi.mocked(apiJson);
const fetcher = vi.mocked(apiFetch);

beforeEach(() => {
  api.mockReset();
  fetcher.mockReset();
});
afterEach(cleanup);

it('allows deleting a group only once the access that ends is known', async () => {
  let usageCalls = 0;
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/admin/teams') return { items: [{ id: 'hr', name: 'HR', created_at: '2026-09-08T00:00:00Z' }] };
    usageCalls += 1;
    if (usageCalls === 1) throw new Error('Nutzung nicht ladbar');
    return { member_count: 3, collections: [{ id: 'c1', name: 'Personalwissen' }], responsible_for: [], bots: [] };
  });
  fetcher.mockResolvedValue({ ok: true } as Response);
  render(<TeamsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'HR löschen' }));

  expect(await screen.findByText('Nutzung nicht ladbar')).toBeTruthy();
  expect(screen.getByText(/verlieren aber jeden Zugriff, den sie nur über diese Gruppe haben/)).toBeTruthy();
  const confirm = screen.getByRole('button', { name: 'Gruppe löschen' }) as HTMLButtonElement;
  expect(confirm.disabled).toBe(true);

  fireEvent.click(screen.getByRole('button', { name: 'Erneut versuchen' }));
  expect(await screen.findByText('Personalwissen')).toBeTruthy();
  expect(screen.queryByText('Nutzung nicht ladbar')).toBeNull();
  fireEvent.click(confirm);
  await waitFor(() => expect(fetcher).toHaveBeenCalledWith('/api/v1/auth/admin/teams/hr', { method: 'DELETE' }));
});
