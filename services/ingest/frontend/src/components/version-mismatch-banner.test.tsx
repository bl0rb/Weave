// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import { AppChrome } from './app-chrome';
import { VersionMismatchBanner } from './version-mismatch-banner';

const auth = vi.hoisted(() => ({ loading: false, user: { username: 'ada', role: 'admin' as 'user' | 'admin' }, logout: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: '/' }));
vi.mock('next/navigation', () => ({ usePathname: () => route.pathname }));
vi.mock('@/lib/auth-context', () => ({
  AuthProvider: ({ children }: { children: React.ReactNode }) => children,
  useAuth: () => auth,
}));
// The shell's other parts are covered by their own tests.
vi.mock('@/components/sidebar-nav', () => ({ SidebarNav: () => null }));
vi.mock('@/components/topbar', () => ({ Topbar: () => null }));
vi.mock('@/lib/navigation-history', () => ({ useNavigationRecorder: () => {} }));
vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));

const api = vi.mocked(apiJson);
// Lets the pending load settle, so "hidden" is asserted after the response arrived.
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
const status = (versions?: object) => ({
  status: 'ok', checked_at: '2026-12-09T10:00:00Z', areas: [], components: [],
  ...(versions ? { versions } : {}),
});
const matching = {
  expected: '0.7.38', mismatch: false,
  components: [{ key: 'ingest-backend', instance: null, version: '0.7.38', state: 'ok' }],
  database: { revision: '0072_x', head: '0072_x', state: 'ok' },
};
const mismatching = {
  ...matching, mismatch: true,
  components: [{ key: 'ingest-backend', instance: null, version: '0.7.37', state: 'outdated' }],
};

beforeEach(() => { api.mockReset(); });
afterEach(() => {
  cleanup();
  auth.user.role = 'admin';
  route.pathname = '/';
  delete window.__WEAVE_INGEST_ENV__;
});

it('warns admins about a version mismatch and links to the status page', async () => {
  api.mockResolvedValue(status(mismatching));
  render(<AppChrome><p>Inhalt</p></AppChrome>);
  const alert = await screen.findByRole('alert');
  expect(alert.textContent).toContain('Versionskonflikt: Die Versionen dieser Installation passen nicht zusammen.');
  expect(screen.getByRole('link', { name: 'Details im Systemstatus' }).getAttribute('href')).toBe('/admin/status');
  expect(screen.getByText('Inhalt')).toBeTruthy();
});

it('never asks the admin endpoint for non-admins', async () => {
  auth.user.role = 'user';
  api.mockResolvedValue(status(mismatching));
  render(<AppChrome><p>Inhalt</p></AppChrome>);
  expect(await screen.findByText('Inhalt')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(api).not.toHaveBeenCalled();
});

it('stays hidden while all versions match', async () => {
  api.mockResolvedValue(status(matching));
  render(<VersionMismatchBanner />);
  await waitFor(() => expect(api).toHaveBeenCalled());
  await settle();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('suspects an older backend when it reports no versions but the frontend is a release', async () => {
  window.__WEAVE_INGEST_ENV__ = { version: '0.7.38' };
  api.mockResolvedValue(status());
  render(<VersionMismatchBanner />);
  expect((await screen.findByRole('alert')).textContent).toContain('vermutlich älter als diese Oberfläche (0.7.38)');
  expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status?frontend_version=0.7.38', expect.anything());
});

it.each([['dev'], [null]])('stays hidden without a versions block when the frontend version is %s', async (version) => {
  window.__WEAVE_INGEST_ENV__ = { version };
  api.mockResolvedValue(status());
  render(<VersionMismatchBanner />);
  await waitFor(() => expect(api).toHaveBeenCalled());
  await settle();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('stays hidden on errors and unexpected bodies', async () => {
  api.mockRejectedValueOnce(new Error('offline'));
  render(<VersionMismatchBanner />);
  await waitFor(() => expect(api).toHaveBeenCalled());
  cleanup();
  api.mockResolvedValueOnce('<html>Bad Gateway</html>');
  render(<VersionMismatchBanner />);
  await waitFor(() => expect(api).toHaveBeenCalledTimes(2));
  await settle();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('leaves the warning to the status page itself', () => {
  route.pathname = '/admin/status';
  api.mockResolvedValue(status(mismatching));
  render(<VersionMismatchBanner />);
  expect(screen.queryByRole('alert')).toBeNull();
  expect(api).not.toHaveBeenCalled();
});
