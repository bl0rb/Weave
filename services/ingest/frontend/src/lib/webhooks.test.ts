// A webhook connection id is one path segment; it is encoded so
// that no id can change the request path.
import { beforeEach, expect, it, vi } from 'vitest';
import { apiFetch, apiJson } from '@/lib/api';
import { deleteWebhookConnection, testWebhookConnection, updateWebhookConnection } from './webhooks';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiFetch: vi.fn(),
  apiJson: vi.fn(),
}));
const fetchMock = vi.mocked(apiFetch);
const jsonMock = vi.mocked(apiJson);

beforeEach(() => {
  fetchMock.mockReset();
  jsonMock.mockReset();
  fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
  jsonMock.mockResolvedValue({});
});

it('encodes the connection id in every connection path', async () => {
  const id = '../x?y#z';
  await updateWebhookConnection(id, { name: 'n' });
  await testWebhookConnection(id);
  await deleteWebhookConnection(id);
  expect(jsonMock.mock.calls.map(([path]) => path)).toEqual([
    '/api/v1/webhooks/connections/..%2Fx%3Fy%23z',
    '/api/v1/webhooks/connections/..%2Fx%3Fy%23z/test',
  ]);
  expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(['/api/v1/webhooks/connections/..%2Fx%3Fy%23z']);
});

it('leaves server-generated ids unchanged', async () => {
  await deleteWebhookConnection('3f2b0c1e-9d4a-4c41-8a55-0e2a7d9c1b10');
  expect(fetchMock).toHaveBeenCalledWith('/api/v1/webhooks/connections/3f2b0c1e-9d4a-4c41-8a55-0e2a7d9c1b10', { method: 'DELETE' });
});
