// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';

import { apiFetch } from '@/lib/api';
import { apiSend, errorMessage } from './admin-shared';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiFetch: vi.fn() }));

afterEach(() => {
  document.documentElement.lang = '';
  vi.mocked(apiFetch).mockReset();
});

it('translates the fallback request error into the active <html lang> locale', async () => {
  vi.mocked(apiFetch).mockImplementation(async () => new Response('Bad gateway', { status: 502 }));
  document.documentElement.lang = 'en';
  await expect(apiSend('/api/v1/x', { method: 'DELETE' })).rejects.toThrow('Request failed (status 502)');
  document.documentElement.lang = 'de';
  await expect(apiSend('/api/v1/x', { method: 'DELETE' })).rejects.toThrow('Anfrage fehlgeschlagen (Status 502)');
});

it('falls back to the default locale when <html lang> is missing or unknown', async () => {
  vi.mocked(apiFetch).mockImplementation(async () => new Response('', { status: 500 }));
  await expect(apiSend('/api/v1/x')).rejects.toThrow('Anfrage fehlgeschlagen (Status 500)');
  document.documentElement.lang = 'fr';
  expect(errorMessage(42)).toBe('Unerwarteter Fehler');
  document.documentElement.lang = 'en-GB';
  expect(errorMessage(42)).toBe('Unexpected error');
});
