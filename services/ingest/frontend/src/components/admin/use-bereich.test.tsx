// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

import { useBereich } from './admin-page-shared';

let query = 'bereich=suche-modelle';
const replace = vi.fn((url: string) => { query = url.split('?')[1] ?? ''; });
vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(query),
  useRouter: () => ({ replace }),
  usePathname: () => '/admin/ki',
}));

const IDS = ['suche-modelle', 'wissensgedaechtnis'] as const;

it('follows a link that only changes ?bereich= on the same page', () => {
  const { result, rerender } = renderHook(() => useBereich(IDS, 'suche-modelle'));
  expect(result.current[0]).toBe('suche-modelle');

  query = 'bereich=wissensgedaechtnis'; // a <Link> inside the section, no remount
  rerender();
  expect(result.current[0]).toBe('wissensgedaechtnis');

  query = 'bereich=unbekannt';
  rerender();
  expect(result.current[0]).toBe('wissensgedaechtnis');

  act(() => result.current[1]('suche-modelle'));
  rerender();
  expect(result.current[0]).toBe('suche-modelle');
  expect(replace).toHaveBeenLastCalledWith('/admin/ki?bereich=suche-modelle', { scroll: false });
});

it('reads and writes a custom parameter name, ignoring ?bereich=', () => {
  query = 'tab=webhooks&bereich=suche-modelle';
  const TABS = ['confluence', 'webhooks'] as const;
  const { result, rerender } = renderHook(() => useBereich(TABS, 'confluence', 'tab'));
  expect(result.current[0]).toBe('webhooks');

  query = 'tab=confluence';
  rerender();
  expect(result.current[0]).toBe('confluence');

  act(() => result.current[1]('webhooks'));
  expect(replace).toHaveBeenLastCalledWith('/admin/ki?tab=webhooks', { scroll: false });
});
