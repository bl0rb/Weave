// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import { PaddleTab } from './paddle-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));

const json = vi.mocked(apiJson);
const capabilities = { profiles: [
  { value: 'ppocrv6_tiny', label: 'PP-OCRv6 tiny', description: '', kind: 'ocr' },
  { value: 'ppocrv6_small', label: 'PP-OCRv6 small', description: '', kind: 'ocr' },
] };

beforeEach(() => {
  json.mockReset();
  json.mockImplementation(async (path, init) => {
    if (path === '/api/v1/paddle/capabilities') return capabilities;
    if (path === '/api/v1/paddle/settings' && init?.method === 'PUT') {
      return { ...JSON.parse(String(init.body)), timeout_seconds: 1500 };
    }
    if (path === '/api/v1/paddle/settings') return { default_profile: 'ppocrv6_tiny', timeout_seconds: 1500 };
    throw new Error(`unexpected ${path}`);
  });
});
afterEach(cleanup);

it('shows the enforced time limit read-only and saves only the default profile (P3-22)', async () => {
  render(<PaddleTab />);
  expect(await screen.findByText(/1500 s/)).toBeTruthy();
  // No editable timeout any more: it is the Celery soft limit from the deployment.
  expect(screen.queryByRole('spinbutton')).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Einstellungen speichern' }));
  await waitFor(() => expect(json.mock.calls.some(([, init]) => init?.method === 'PUT')).toBe(true));
  const body = JSON.parse(String(json.mock.calls.find(([, init]) => init?.method === 'PUT')?.[1]?.body));
  expect(body).toEqual({ default_profile: 'ppocrv6_tiny' });
});
