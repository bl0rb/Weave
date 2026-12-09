import { afterEach, expect, it, vi } from 'vitest';

import { GET } from './route';

afterEach(() => { vi.unstubAllEnvs(); });

async function runtimeEnv(): Promise<Record<string, unknown>> {
  const body = await (await GET()).text();
  return JSON.parse(body.replace(/^window\.__WEAVE_INGEST_ENV__ = /, '').replace(/;$/, ''));
}

it('exposes the image version read at request time', async () => {
  vi.stubEnv('WEAVE_VERSION', ' 0.7.39 ');
  expect((await runtimeEnv()).version).toBe('0.7.39');
});

it('reports no version when WEAVE_VERSION is unset or blank', async () => {
  vi.stubEnv('WEAVE_VERSION', '');
  expect((await runtimeEnv()).version).toBeNull();
});
