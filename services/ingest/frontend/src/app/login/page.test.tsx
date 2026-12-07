// @vitest-environment jsdom
// The OIDC provider slug is one path segment of the authorize URL;
// a slug with '/', '?' or '#' must not change the path or start a query.
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import LoginPage from './page';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/api-base', () => ({ resolveApiBaseUrl: () => 'https://api.test' }));
const api = vi.mocked(apiJson);

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('encodes the provider slug as a single path segment', async () => {
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/providers') return { items: [{ slug: 'a/b?c#d', display_name: 'Odd IdP' }], total: 1 };
    throw new Error(`unexpected ${path}`);
  });
  const assign = vi.fn();
  vi.stubGlobal('location', { ...window.location, search: '', assign });

  render(<LoginPage />);
  fireEvent.click(await screen.findByRole('button', { name: /Odd IdP/ }));

  expect(assign).toHaveBeenCalledWith('https://api.test/api/v1/auth/oidc/a%2Fb%3Fc%23d/authorize');
});
