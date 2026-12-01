// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import ImportRunPage from './page';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));
vi.mock('next/navigation', () => ({ useParams: () => ({ id: 'run-1' }), useRouter: () => ({ push: vi.fn(), back: vi.fn() }) }));
const auth = vi.hoisted(() => ({ user: { id: 'u1', role: 'contributor' } as { id: string; role: string } | null }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => auth }));

const api = vi.mocked(apiJson);
const run = {
  id: 'run-1', kind: 'confluence', status: 'finished' as const, scope_type: 'page', scope_value: '42',
  root_page_title: 'Servicehandbuch', can_sync: true, can_edit: true,
  pages_discovered: 1, pages_imported: 1, pages_failed: 0, attachments_saved: 0,
  artifact_bytes: 0, content_bytes: 20, created_at: '2026-09-14T08:00:00Z', updated_at: '2026-09-14T08:01:00Z',
  started_at: '2026-09-14T08:00:00Z', finished_at: '2026-09-14T08:01:00Z', owner: { id: 'u1', username: 'Ada' },
  current_page_title: '', error_message: null, cancel_requested: false, errors: [], jobs: [],
};

beforeEach(() => {
  api.mockReset();
  api.mockResolvedValue(run);
  auth.user = { id: 'u1', role: 'contributor' };
});
afterEach(cleanup);

it('offers edit-and-rerun to the run owner', async () => {
  render(<ImportRunPage />);
  const link = await screen.findByRole('link', { name: 'Import bearbeiten' });
  expect(link.getAttribute('href')).toBe('/imports/new?from=run-1');
});

it('hides edit-and-rerun from an admin who does not own the run but keeps sync now', async () => {
  auth.user = { id: 'admin-1', role: 'admin' };
  render(<ImportRunPage />);
  await screen.findByRole('button', { name: 'Jetzt synchronisieren' });
  expect(screen.queryByRole('link', { name: 'Import bearbeiten' })).toBeNull();
});
