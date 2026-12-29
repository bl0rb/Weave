// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { listWebhookConnections, listWebhookDeliveries, testWebhookConnection, updateWebhookConnection, type WebhookConnection } from '@/lib/webhooks';
import { WebhookConnectionsTab } from './webhook-connections-tab';

vi.mock('@/lib/webhooks', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/webhooks')>(),
  listWebhookConnections: vi.fn(), listWebhookDeliveries: vi.fn(), testWebhookConnection: vi.fn(), updateWebhookConnection: vi.fn(),
}));

let finishTest: () => void;

beforeEach(() => {
  let connection = { id: 'one', name: 'Alt', url: 'https://alt.example', has_secret: false, events: ['document.exported'], enabled: true, created_at: '2026-12-01T00:00:00Z' } as unknown as WebhookConnection;
  vi.mocked(listWebhookConnections).mockImplementation(async () => ({ items: [connection] }));
  vi.mocked(listWebhookDeliveries).mockResolvedValue({ items: [] } as unknown as Awaited<ReturnType<typeof listWebhookDeliveries>>);
  vi.mocked(testWebhookConnection).mockImplementation(() => new Promise(resolve => {
    finishTest = () => resolve({ ok: true } as Awaited<ReturnType<typeof testWebhookConnection>>);
  }));
  vi.mocked(updateWebhookConnection).mockImplementation(async (_id, body) => (connection = { ...connection, ...body } as WebhookConnection));
});
afterEach(cleanup);

async function changeAddress() {
  fireEvent.click(screen.getByRole('button', { name: 'Alt bearbeiten' }));
  fireEvent.change(screen.getByRole('textbox', { name: /^URL/ }), { target: { value: 'https://neu.example' } });
  fireEvent.click(screen.getByRole('button', { name: 'Änderungen speichern' }));
  await waitFor(() => expect(screen.getByText('https://neu.example')).toBeTruthy());
}

it('drops a finished test result once the connection was edited', async () => {
  render(<WebhookConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Test' }));
  await act(async () => finishTest());
  expect(screen.getByText('Verbindung erfolgreich')).toBeTruthy();

  await changeAddress();
  expect(screen.queryByText('Verbindung erfolgreich')).toBeNull();
});

it('ignores a test that was still running when the connection was edited', async () => {
  render(<WebhookConnectionsTab />);
  fireEvent.click(await screen.findByRole('button', { name: 'Test' }));
  await changeAddress();
  await act(async () => finishTest());
  expect(screen.queryByText('Verbindung erfolgreich')).toBeNull();
});
