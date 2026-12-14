// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { I18nProvider } from '@/i18n/provider';
import { apiJson } from '@/lib/api';
import { REVIEW_TASKS_CHANGED_EVENT } from '@/lib/review-tasks';
import { CHANGES_CHANGED_EVENT } from '@/lib/document-freshness';
import { SidebarNav } from './sidebar-nav';

const auth = vi.hoisted(() => ({ user: { username: 'ada', role: 'user' as 'user' | 'admin' }, logout: vi.fn() }));
const navigation = vi.hoisted(() => ({ push: vi.fn(), refresh: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: '/' }));
vi.mock('next/navigation', () => ({ useRouter: () => navigation, usePathname: () => route.pathname }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));
vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn().mockResolvedValue({ items: [], total: 0 }) }));

afterEach(() => {
  cleanup();
  auth.user.role = 'user';
  route.pathname = '/';
  vi.mocked(apiJson).mockReset();
  vi.mocked(apiJson).mockResolvedValue({ items: [], total: 0 });
});

it('renders English labels when the locale is English', async () => {
  // ThemeToggle reads this on mount; jsdom has no real implementation.
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  render(
    <I18nProvider initialLocale="en">
      <SidebarNav open={false} onOpenChange={() => {}} />
    </I18nProvider>,
  );

  expect(await screen.findByText('Overview')).toBeTruthy();
  expect(screen.queryByText('Tasks')).toBeNull();
  expect(screen.getByText('Knowledge spaces')).toBeTruthy();
  expect(screen.getByText('Documents')).toBeTruthy();
  expect(screen.queryByText('Wissensbereiche')).toBeNull();
  // Verbindungen sits right below Wissensbereiche, no longer in the profile menu.
  const links = screen.getAllByRole('link').filter(link => link.closest('nav'));
  expect(links.map(link => link.getAttribute('href'))).toEqual(['/', '/documents', '/aenderungen', '/knowledge', '/connections']);
  expect(screen.getByText('Changes')).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: /ada/i }));
  expect(screen.getByRole('button', { name: 'English' })).toBeTruthy();
  expect(screen.getByText('Settings')).toBeTruthy();
  expect(screen.getByText('Sign out')).toBeTruthy();
  expect(screen.getAllByText('Connections')).toHaveLength(1);
});

const SUMMARY = '/api/v1/portal/sidebar-summary';
const summary = (values: Partial<Record<'review_documents' | 'review_tasks_open' | 'changes_unread' | 'active_work', number>> = {}) => (
  { review_documents: 0, review_tasks_open: 0, changes_unread: 0, active_work: 0, ...values }
);

function mockApi(writableSpaces: number, openTasks: () => number) {
  vi.mocked(apiJson).mockImplementation(async (path) => {
    if (path === '/api/v1/collections') return { items: Array.from({ length: writableSpaces }, (_, i) => ({ collection_id: `c${i}`, can_upload: true, can_manage: false })) };
    if (path === SUMMARY) return summary({ review_tasks_open: openTasks() });
    return { items: [], total: 0 };
  });
}
const navHrefs = () => screen.getAllByRole('link').filter(link => link.closest('nav')).map(link => link.getAttribute('href'));

it('shows Prüfaufgaben with the active-task badge to owners and members of a space', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  let open = 4;
  mockApi(1, () => open);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  const link = await screen.findByRole('link', { name: /Prüfaufgaben/ });
  expect(navHrefs()).toEqual(['/', '/documents', '/pruefaufgaben', '/rueckmeldungen', '/aenderungen', '/knowledge', '/connections']);
  await waitFor(() => expect(link.textContent).toContain('4'));
  // The inbox announces a change: the badge refreshes without a navigation.
  open = 0;
  act(() => { window.dispatchEvent(new Event(REVIEW_TASKS_CHANGED_EVENT)); });
  await waitFor(() => expect(link.textContent).toBe('Prüfaufgaben'));
});

it('shows Prüfaufgaben to admins without checking their spaces', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  auth.user.role = 'admin';
  mockApi(0, () => 2);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  const link = await screen.findByRole('link', { name: /Prüfaufgaben/ });
  await waitFor(() => expect(link.textContent).toContain('2'));
  expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === '/api/v1/collections')).toBe(false);
});

it('hides Prüfaufgaben from readers and never loads their count', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  mockApi(0, () => 5);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  await waitFor(() => expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === '/api/v1/collections')).toBe(true));
  await waitFor(() => expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === SUMMARY)).toBe(true));
  expect(screen.queryByRole('link', { name: /Prüfaufgaben/ })).toBeNull();
  expect(screen.queryByText('5')).toBeNull();
  expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === '/api/v1/portal/review-tasks/count')).toBe(false);
});

it('shows Feedbacks right after Prüfaufgaben to owners/members and admins, not to readers', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  mockApi(1, () => 0);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  expect((await screen.findByRole('link', { name: 'Feedbacks' })).getAttribute('href')).toBe('/rueckmeldungen');
  cleanup();

  auth.user.role = 'admin';
  mockApi(0, () => 0);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  expect(await screen.findByRole('link', { name: 'Feedbacks' })).toBeTruthy();
  expect(navHrefs()).toEqual(['/', '/documents', '/pruefaufgaben', '/rueckmeldungen', '/aenderungen', '/knowledge', '/connections']);
  cleanup();

  auth.user.role = 'user';
  mockApi(0, () => 0);
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  await waitFor(() => expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === '/api/v1/collections')).toBe(true));
  await screen.findByRole('link', { name: 'Übersicht' });
  expect(screen.queryByRole('link', { name: 'Feedbacks' })).toBeNull();
  expect(navHrefs()).not.toContain('/rueckmeldungen');
});

it('marks Feedbacks, not Prüfaufgaben, as the current page on /rueckmeldungen, in English as "Feedback"', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  route.pathname = '/rueckmeldungen';
  mockApi(1, () => 0);
  render(<I18nProvider initialLocale="en"><SidebarNav open={false} onOpenChange={() => {}} /></I18nProvider>);
  expect((await screen.findByRole('link', { name: 'Feedback' })).getAttribute('aria-current')).toBe('page');
  expect(screen.getByRole('link', { name: 'Review tasks' }).getAttribute('aria-current')).toBeNull();
});

it('loads every badge and the activity flag with one summary request, without redirecting to login', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  auth.user.role = 'admin';
  vi.mocked(apiJson).mockImplementation(async (path) => (path === SUMMARY ? summary({ review_documents: 7, review_tasks_open: 2, changes_unread: 3 }) : { items: [], total: 0 }));
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  await waitFor(() => expect(screen.getByRole('link', { name: /Dokumente/ }).textContent).toContain('7'));
  expect(screen.getByRole('link', { name: /Prüfaufgaben/ }).textContent).toContain('2');
  expect(screen.getByRole('link', { name: /Änderungen/ }).textContent).toContain('3');
  const paths = vi.mocked(apiJson).mock.calls.map(call => String(call[0]));
  expect(paths.filter(path => path === SUMMARY)).toHaveLength(1);
  expect(paths.some(path => path.startsWith('/api/v1/portal/documents') || path.startsWith('/api/v1/search') || path.startsWith('/api/v1/import/runs') || path.endsWith('/count'))).toBe(false);
  expect(vi.mocked(apiJson).mock.calls.find(call => call[0] === SUMMARY)?.[1]).toMatchObject({ skipAuthRedirect: true });
});

it('highlights Verbindungen on import and new-source pages', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  for (const pathname of ['/imports/run-1', '/imports/new', '/sources/new']) {
    route.pathname = pathname;
    render(<SidebarNav open={false} onOpenChange={() => {}} />);
    expect((await screen.findByRole('link', { name: 'Verbindungen' })).getAttribute('aria-current')).toBe('page');
    cleanup();
  }
});

it('shows Änderungen to everybody with the unread badge, refreshed when the feed marks notifications read', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  let unread = 3;
  vi.mocked(apiJson).mockImplementation(async (path) => {
    if (path === SUMMARY) return summary({ changes_unread: unread });
    return { items: [], total: 0 };
  });
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  const link = await screen.findByRole('link', { name: /Änderungen/ });
  expect(link.getAttribute('href')).toBe('/aenderungen');
  await waitFor(() => expect(link.textContent).toContain('3'));
  unread = 0;
  act(() => { window.dispatchEvent(new Event(CHANGES_CHANGED_EVENT)); });
  await waitFor(() => expect(link.textContent).toBe('Änderungen'));
});

it('hides the Änderungen badge when the count cannot be loaded', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  vi.mocked(apiJson).mockImplementation(async (path) => {
    if (path === SUMMARY) throw new Error('offline');
    return { items: [], total: 0 };
  });
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  const link = await screen.findByRole('link', { name: /Änderungen/ });
  await waitFor(() => expect(vi.mocked(apiJson).mock.calls.some(call => call[0] === SUMMARY)).toBe(true));
  expect(link.textContent).toBe('Änderungen');
});

it('lists the Benchmark area for administrators, not for bot administrators', async () => {
  window.matchMedia = window.matchMedia || (() => ({ matches: false }) as MediaQueryList);
  route.pathname = '/admin';
  auth.user.role = 'admin';
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  expect((await screen.findByRole('link', { name: 'Benchmark' })).getAttribute('href')).toBe('/admin/benchmark');
  expect(navHrefs()).toEqual(['/admin', '/admin/konten', '/admin/ki', '/admin/verarbeitung', '/admin/betrieb',
    '/admin/benchmark', '/admin/status']);
  cleanup();

  route.pathname = '/admin/benchmark';
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  expect((await screen.findByRole('link', { name: 'Benchmark' })).getAttribute('aria-current')).toBe('page');
  cleanup();

  route.pathname = '/admin/ki';
  (auth.user as { role: string }).role = 'bot_admin';
  render(<SidebarNav open={false} onOpenChange={() => {}} />);
  await screen.findByRole('link', { name: 'Bots & KI' });
  expect(screen.queryByRole('link', { name: 'Benchmark' })).toBeNull();
});
