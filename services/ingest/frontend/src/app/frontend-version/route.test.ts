import { afterEach, expect, it, vi } from 'vitest';

import { GET } from './route';

afterEach(() => { vi.unstubAllEnvs(); });

it('serves the current WEAVE_VERSION uncached', async () => {
  vi.stubEnv('WEAVE_VERSION', ' 0.7.39 ');
  const response = await GET();
  expect(response.headers.get('Cache-Control')).toBe('no-store');
  expect(await response.json()).toEqual({ version: '0.7.39' });
});

it('serves null for an image built without a version', async () => {
  vi.stubEnv('WEAVE_VERSION', '');
  expect(await (await GET()).json()).toEqual({ version: null });
});
