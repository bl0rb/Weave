// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError, apiJson } from '@/lib/api';
import SettingsPage from './page';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const auth = vi.hoisted(() => ({ user: { role: 'user', advanced_options_enabled: false } as { role: string; advanced_options_enabled: boolean } | null, refresh: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
const api = vi.mocked(apiJson);

beforeEach(() => {
  auth.user = { role: 'user', advanced_options_enabled: false };
  auth.refresh.mockReset();
  auth.refresh.mockResolvedValue(undefined);
  api.mockReset();
  api.mockImplementation(async path => path === '/api/v1/auth/tokens' ? { items: [] } : {});
});
afterEach(cleanup);

const toggle = () => screen.getByRole('switch', { name: 'Erweiterte Optionen aktivieren' });

it('shows the stored advanced options setting', async () => {
  auth.user = { role: 'user', advanced_options_enabled: true };
  render(<SettingsPage />);
  expect(screen.getByRole('heading', { name: 'Einstellungen' })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Persönliche Einstellungen' })).toBeTruthy();
  expect(toggle().getAttribute('aria-checked')).toBe('true');
  await screen.findByText(/Noch keine API-Token/);
});

it('saves the setting on the own account and refreshes the signed-in user', async () => {
  render(<SettingsPage />);
  expect(toggle().getAttribute('aria-checked')).toBe('false');
  fireEvent.click(toggle());
  // Optimistic while the save runs.
  expect(toggle().getAttribute('aria-checked')).toBe('true');
  await waitFor(() => expect(auth.refresh).toHaveBeenCalledTimes(1));
  const call = api.mock.calls.find(([path, init]) => path === '/api/v1/auth/me' && init?.method === 'PATCH');
  expect(JSON.parse(call?.[1]?.body as string)).toEqual({ advanced_options_enabled: true });
});

it('reverts the switch and shows the error when saving fails', async () => {
  api.mockImplementation(async (path, init) => {
    if (path === '/api/v1/auth/me' && init?.method === 'PATCH') throw new ApiError(500, 'Speichern fehlgeschlagen');
    return path === '/api/v1/auth/tokens' ? { items: [] } : {};
  });
  render(<SettingsPage />);
  fireEvent.click(toggle());
  expect((await screen.findByRole('alert')).textContent).toBe('Speichern fehlgeschlagen');
  expect(toggle().getAttribute('aria-checked')).toBe('false');
  expect(auth.refresh).not.toHaveBeenCalled();
});
