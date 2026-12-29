// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import { SourceCatalog } from './source-catalog';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
vi.mock('@/lib/auth-context', () => ({ useAuth: () => ({ user: { role: 'admin' } }) }));
afterEach(cleanup);

it('keeps a manual-only entry manual when only its title is edited', async () => {
  const entry = {
    id: 'e1', title: 'Satzung', description: '', category: 'reference', publisher: '', start_url: 'https://example.com/', host: 'example.com',
    crawl_scope: 'prefix', include_linked_documents: false, max_pages: null, interval_seconds: null, legal_source: false,
  };
  const api = vi.mocked(apiJson);
  api.mockImplementation(async (path, init) => init?.method === 'PATCH' ? entry : path === '/api/v1/source-catalog' ? { items: [entry], can_manage: true } : { items: [] });
  render(<SourceCatalog />);
  fireEvent.click(await screen.findByRole('button', { name: /Satzung.*bearbeiten/ }));
  fireEvent.change(screen.getByDisplayValue('Satzung'), { target: { value: 'Satzungen' } });
  fireEvent.click(screen.getByRole('button', { name: 'Speichern' }));
  await waitFor(() => expect(api.mock.calls.some(([, init]) => init?.method === 'PATCH')).toBe(true));
  const patch = api.mock.calls.find(([, init]) => init?.method === 'PATCH');
  expect(JSON.parse(patch?.[1]?.body as string)).toMatchObject({ title: 'Satzungen', interval_seconds: null });
});
