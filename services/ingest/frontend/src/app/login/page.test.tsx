// @vitest-environment jsdom
// Login page: an enabled OIDC provider (e.g. Entra ID) is the primary
// sign-in with "Lokal anmelden" as the one secondary choice; without one
// the local form shows straight away.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import LoginPage from './page';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/api-base', () => ({ resolveApiBaseUrl: () => 'https://api.test' }));
const api = vi.mocked(apiJson);

const entra = { slug: 'entra', display_name: 'Entra ID', access_denied_message: 'Zugriff bei der IT beantragen.' };

function withProviders(items: unknown[] | Error) {
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/providers') {
      if (items instanceof Error) throw items;
      return { items, total: items.length };
    }
    throw new Error(`unexpected ${path}`);
  });
}

function stubLocation(search = '') {
  const assign = vi.fn();
  vi.stubGlobal('location', { ...window.location, search, assign });
  return assign;
}

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  api.mockReset();
  vi.unstubAllGlobals();
});

// The OIDC provider slug is one path segment of the authorize URL;
// a slug with '/', '?' or '#' must not change the path or start a query.
it('encodes the provider slug as a single path segment', async () => {
  withProviders([{ slug: 'a/b?c#d', display_name: 'Odd IdP' }]);
  const assign = stubLocation();

  render(<LoginPage />);
  fireEvent.click(await screen.findByRole('button', { name: /Odd IdP/ }));

  expect(assign).toHaveBeenCalledWith('https://api.test/api/v1/auth/oidc/a%2Fb%3Fc%23d/authorize');
});

it('shows the enabled provider first and keeps the local form collapsed', async () => {
  withProviders([entra]);
  stubLocation();

  render(<LoginPage />);
  const provider = await screen.findByRole('button', { name: /Entra ID/ });
  const local = screen.getByRole('button', { name: 'Lokal anmelden' });

  expect(local.getAttribute('aria-expanded')).toBe('false');
  // Provider sign-in is the primary (default) button, the local toggle the
  // secondary (outline) one; see components/ui/button.tsx.
  expect(provider.className).toContain('brand-btn-primary');
  expect(provider.className).not.toContain('brand-btn-outline');
  expect(local.className).toContain('brand-btn-outline');
  expect(local.className).not.toContain('brand-btn-primary');
  expect(provider.compareDocumentPosition(local) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.queryByLabelText('Benutzername oder E-Mail')).toBeNull();
  expect(screen.queryByLabelText('Passwort')).toBeNull();
});

it('stacks several providers as primary sign-ins above the one local toggle', async () => {
  withProviders([entra, { slug: 'keycloak', display_name: 'Keycloak' }]);
  stubLocation();

  render(<LoginPage />);
  const first = await screen.findByRole('button', { name: /Entra ID/ });
  const second = screen.getByRole('button', { name: /Keycloak/ });
  const locals = screen.getAllByRole('button', { name: 'Lokal anmelden' });

  expect(locals).toHaveLength(1);
  expect(first.className).toBe(second.className);
  expect(second.compareDocumentPosition(locals[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

it('expands the local form on the same page and focuses the first field', async () => {
  withProviders([entra]);
  const assign = stubLocation();

  render(<LoginPage />);
  fireEvent.click(await screen.findByRole('button', { name: 'Lokal anmelden' }));

  const identifier = screen.getByLabelText('Benutzername oder E-Mail');
  expect(document.activeElement).toBe(identifier);
  expect(screen.getByLabelText('Passwort')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Anmelden' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Lokal anmelden' })).toBeNull();
  // Entra stays available above the expanded form.
  expect(screen.getByRole('button', { name: /Entra ID/ })).toBeTruthy();
  expect(assign).not.toHaveBeenCalled();
});

it('signs in locally from the expanded form', async () => {
  api.mockImplementation(async path => {
    if (path === '/api/v1/auth/providers') return { items: [entra], total: 1 };
    if (path === '/api/v1/auth/login') return {};
    throw new Error(`unexpected ${path}`);
  });
  const assign = stubLocation();

  render(<LoginPage />);
  fireEvent.click(await screen.findByRole('button', { name: 'Lokal anmelden' }));
  fireEvent.change(screen.getByLabelText('Benutzername oder E-Mail'), { target: { value: 'admin' } });
  fireEvent.change(screen.getByLabelText('Passwort'), { target: { value: 'secret' } });
  fireEvent.click(screen.getByRole('button', { name: 'Anmelden' }));

  await waitFor(() => expect(assign).toHaveBeenCalledWith('/'));
  const login = api.mock.calls.find(([path]) => path === '/api/v1/auth/login');
  expect(JSON.parse(String(login?.[1]?.body))).toEqual({ identifier: 'admin', password: 'secret' });
});

it('shows the local form immediately when no provider is enabled', async () => {
  withProviders([]);
  stubLocation();

  render(<LoginPage />);
  const identifier = await screen.findByLabelText('Benutzername oder E-Mail');

  expect(document.activeElement).toBe(identifier);
  expect(screen.getByLabelText('Passwort')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Lokal anmelden' })).toBeNull();
});

it('falls back to the local form when the provider list cannot be loaded', async () => {
  withProviders(new Error('offline'));
  stubLocation();

  render(<LoginPage />);

  expect(await screen.findByLabelText('Benutzername oder E-Mail')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Lokal anmelden' })).toBeNull();
});

it('renders neither layout until the provider check resolves', async () => {
  let resolve: (value: unknown) => void = () => {};
  api.mockImplementation(path => {
    if (path === '/api/v1/auth/providers') return new Promise(r => { resolve = r; });
    throw new Error(`unexpected ${path}`);
  });
  stubLocation();

  render(<LoginPage />);
  await waitFor(() => expect(api).toHaveBeenCalledWith('/api/v1/auth/providers', expect.anything()));

  expect(screen.getByRole('status')).toBeTruthy();
  expect(screen.queryByLabelText('Benutzername oder E-Mail')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Lokal anmelden' })).toBeNull();

  resolve({ items: [entra], total: 1 });

  expect(await screen.findByRole('button', { name: 'Lokal anmelden' })).toBeTruthy();
  expect(screen.queryByLabelText('Benutzername oder E-Mail')).toBeNull();
});

it('keeps the local form after the check timed out and adds a late provider on top', async () => {
  vi.useFakeTimers();
  let resolve: (value: unknown) => void = () => {};
  api.mockImplementation(path => {
    if (path === '/api/v1/auth/providers') return new Promise(r => { resolve = r; });
    throw new Error(`unexpected ${path}`);
  });
  stubLocation();

  render(<LoginPage />);
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });

  expect(screen.getByLabelText('Benutzername oder E-Mail')).toBeTruthy();
  expect(screen.getByText(/nicht rechtzeitig geprüft/)).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Erneut prüfen' })).toBeTruthy();

  await act(async () => { resolve({ items: [entra], total: 1 }); });

  // The organisation sign-in appears on top; the local form the person may
  // already be typing in stays open, so there is no expand button.
  expect(screen.getByRole('button', { name: /Entra ID/ })).toBeTruthy();
  expect(screen.getByLabelText('Benutzername oder E-Mail')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Lokal anmelden' })).toBeNull();
  expect(screen.queryByText(/nicht rechtzeitig geprüft/)).toBeNull();
});

it('carries the chat handoff into the provider sign-in', async () => {
  withProviders([entra]);
  const assign = stubLocation('?handoff=1&handoff_state=s');

  render(<LoginPage />);
  fireEvent.click(await screen.findByRole('button', { name: /Entra ID/ }));

  expect(assign).toHaveBeenCalledWith('https://api.test/api/v1/auth/oidc/entra/authorize?handoff=1&handoff_state=s');
});

it('shows the provider denial above the primary sign-in, local form still collapsed', async () => {
  withProviders([entra]);
  stubLocation('?denied=entra');

  render(<LoginPage />);
  const provider = await screen.findByRole('button', { name: /Entra ID/ });
  const banner = screen.getByRole('status');

  expect(banner.textContent).toBe('Zugriff bei der IT beantragen.');
  expect(banner.compareDocumentPosition(provider) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Lokal anmelden' })).toBeTruthy();
  expect(screen.queryByLabelText('Benutzername oder E-Mail')).toBeNull();
});
