// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import { LogsTab } from './logs-tab';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
const api = vi.mocked(apiJson);
afterEach(cleanup);

it('clears the service filter with the other filters', async () => {
  api.mockResolvedValue({
    items: [{ id: '1', service: 'knowledge', level: 'INFO', worker_name: 'w1', task_name: null, exc_text: null, message: 'Hallo', created_at: '2026-12-01T00:00:00Z' }],
    total: 1,
  });
  render(<LogsTab />);
  await screen.findByRole('option', { name: 'knowledge' });
  const service = screen.getByRole('option', { name: 'knowledge' }).closest('select')!;
  fireEvent.change(service, { target: { value: 'knowledge' } });
  api.mockClear();

  fireEvent.click(screen.getByRole('button', { name: 'Zurücksetzen' }));
  await waitFor(() => expect(service.value).toBe(''));
  expect(api).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole('button', { name: 'Aktualisieren' }));
  await waitFor(() => expect(api).toHaveBeenCalledTimes(2));
  for (const [path] of api.mock.calls) expect(path).not.toContain('service=');
});
