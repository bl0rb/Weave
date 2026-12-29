// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { NoAccess } from '@/components/chat/no-access';

const { replaceMock } = vi.hoisted(() => ({ replaceMock: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: replaceMock, refresh: () => {} }),
}));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('stays on the page and says so when the logout fails', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(new Response(null, { status: 403 }))
    .mockResolvedValueOnce(new Response('{"ok":true}', { status: 200 })));
  render(<NoAccess />);

  fireEvent.click(screen.getByRole('button', { name: 'Abmelden' }));
  expect(await screen.findByText(/Die Abmeldung ist fehlgeschlagen/)).toBeTruthy();
  expect(replaceMock).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('button', { name: 'Abmelden' }));
  await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/login'));
});
