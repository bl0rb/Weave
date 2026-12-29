// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { apiJson } from '@/lib/api';
import { BotSharing } from './bot-sharing';

vi.mock('@/lib/api', async importOriginal => ({ ...await importOriginal<typeof import('@/lib/api')>(), apiJson: vi.fn() }));
afterEach(cleanup);

it('takes over only a hit of the current query on Enter', async () => {
  vi.mocked(apiJson).mockImplementation(async path => ({
    items: path.includes('q=an') ? [{ id: 'u1', username: 'andrea', display_name: null, team: null }] : [],
  }));
  const onGrantsChange = vi.fn();
  render(<BotSharing isPublic={false} onPublicChange={vi.fn()} grants={[]} onGrantsChange={onGrantsChange} teams={[]} canEditOwners />);
  const search = screen.getByRole('searchbox');
  fireEvent.change(search, { target: { value: 'an' } });
  await screen.findByRole('button', { name: 'andrea' });
  fireEvent.change(search, { target: { value: 'boris' } });
  fireEvent.keyDown(search, { key: 'Enter' });
  expect(onGrantsChange).not.toHaveBeenCalled();
  expect(await screen.findByText('Keine Person gefunden.')).toBeTruthy();
  fireEvent.change(search, { target: { value: 'an' } });
  await screen.findByRole('button', { name: 'andrea' });
  fireEvent.keyDown(search, { key: 'Enter' });
  expect(onGrantsChange).toHaveBeenCalledWith([expect.objectContaining({ user_id: 'u1' })]);
});
