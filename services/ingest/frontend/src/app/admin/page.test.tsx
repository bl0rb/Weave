// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { ApiError, apiJson } from '@/lib/api';
import AdminPage from './page';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ user: { username: 'Ada', role: 'admin' } }) }));
vi.mock('@/components/admin/admin-statistics', () => ({ AdminStatisticsSection: () => null }));
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(''),
  useRouter: () => ({ replace: vi.fn() }),
  usePathname: () => '/admin',
}));

const api = vi.mocked(apiJson);
const REINDEX = '/api/v1/admin/retrieval-provider/reindex-status';
const HEALTHY: Record<string, unknown> = {
  '/api/v1/admin/backup/runs': { runs: [{ kind: 'export', status: 'finished', created_at: new Date().toISOString(), finished_at: new Date().toISOString() }] },
  '/api/v1/auth/admin/chat-provider': { configured: true, enabled: true },
  '/api/v1/auth/admin/retrieval-provider': { embedding_model: 'm', rerank_provider: 'none' },
  [REINDEX]: { total: 3, by_status: {} },
  '/api/v1/admin/knowledge/rebuild-status': { total_releases: 0, pending: 0, sent: 0, failed: 0 },
};

function respond(reindex: () => Promise<unknown>) {
  api.mockImplementation(path => path === REINDEX ? reindex() : Promise.resolve(HEALTHY[path] ?? { items: [] }));
}

beforeEach(() => api.mockReset());
afterEach(cleanup);

it('gives the all-clear only after every status was loaded', async () => {
  let finish: (value: unknown) => void = () => {};
  respond(() => new Promise(resolve => { finish = resolve; }));
  render(<AdminPage />);
  await waitFor(() => expect(screen.getAllByText('Wird geladen …').length).toBe(2));
  expect(screen.queryByText('Alles läuft.')).toBeNull();
  expect(screen.queryByText('Keine offenen Punkte.')).toBeNull();

  finish(HEALTHY[REINDEX]);
  expect(await screen.findByText('Alles läuft.')).toBeTruthy();
  expect(screen.getByText('Keine offenen Punkte.')).toBeTruthy();
});

it('says that the status is incomplete when a request fails', async () => {
  respond(() => Promise.reject(new ApiError(503, 'nicht erreichbar')));
  render(<AdminPage />);
  expect((await screen.findAllByText('Status nicht vollständig abrufbar.')).length).toBe(2);
  expect(screen.queryByText('Alles läuft.')).toBeNull();
  expect(screen.queryByText('Keine offenen Punkte.')).toBeNull();
});

it('treats an endpoint that does not exist yet as omitted', async () => {
  respond(() => Promise.reject(new ApiError(404, 'Not Found')));
  render(<AdminPage />);
  expect(await screen.findByText('Alles läuft.')).toBeTruthy();
});
