// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { apiJson } from '@/lib/api';
import { loadAdminSystemStatus, versionWarning, type AdminSystemStatus, type SystemVersions } from './system-status';

vi.mock('@/lib/api', async importOriginal => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  apiJson: vi.fn(),
}));

const api = vi.mocked(apiJson);
const base: AdminSystemStatus = { status: 'ok', checked_at: '2026-12-09T10:00:00Z', areas: [], components: [] };
const versions = (patch: Partial<SystemVersions> = {}): SystemVersions => ({
  expected: '0.7.38',
  mismatch: false,
  components: [
    { key: 'ingest-backend', instance: null, version: '0.7.38', state: 'ok' },
    { key: 'ingest-worker', instance: 'celery@a', version: '0.7.38', state: 'ok' },
  ],
  database: { revision: '0072_x', head: '0072_x', state: 'ok' },
  ...patch,
});

describe('versionWarning', () => {
  it('stays quiet when every version matches', () => {
    expect(versionWarning({ ...base, versions: versions() }, '0.7.38')).toBeNull();
  });

  it('names the outdated components and the database state on a mismatch', () => {
    const outdated = { key: 'ingest-backend', instance: null, version: '0.7.37', state: 'outdated' as const };
    const status = { ...base, versions: versions({
      mismatch: true,
      components: [outdated, { key: 'ingest-worker', instance: 'celery@a', version: '0.7.38', state: 'ok' }],
      database: { revision: '0071_y', head: '0072_x', state: 'pending' },
    }) };
    expect(versionWarning(status, '0.7.38')).toEqual({
      kind: 'mismatch', expected: '0.7.38', outdated: [outdated],
      database: { revision: '0071_y', head: '0072_x', state: 'pending' },
    });
  });

  it('suspects an older backend when it sends no versions but the frontend is a release', () => {
    expect(versionWarning(base, '0.7.38')).toEqual({ kind: 'backendUnversioned', frontendVersion: '0.7.38' });
    expect(versionWarning(base, 'v0.7.39-rc.1')).toEqual({ kind: 'backendUnversioned', frontendVersion: 'v0.7.39-rc.1' });
  });

  it('does not warn about a missing versions block for dev or unknown frontends', () => {
    expect(versionWarning(base, 'dev')).toBeNull();
    expect(versionWarning(base, null)).toBeNull();
    // Same release pattern as the backend: these are dev builds there too.
    expect(versionWarning(base, '0.7.38.1')).toBeNull();
    expect(versionWarning(base, '0.7.38+b1')).toBeNull();
  });
});

describe('loadAdminSystemStatus', () => {
  const served = vi.fn<typeof fetch>();
  beforeEach(() => {
    api.mockReset(); api.mockResolvedValue(base);
    // /frontend-version unreadable by default: the version this tab loaded is used.
    served.mockReset(); served.mockRejectedValue(new TypeError('offline'));
    vi.stubGlobal('fetch', served);
  });
  afterEach(() => { delete window.__WEAVE_INGEST_ENV__; vi.unstubAllGlobals(); });

  it('compares the version the frontend serves now, not the one this tab loaded', async () => {
    // Tab opened on 0.7.38, frontend updated to 0.7.39 since.
    window.__WEAVE_INGEST_ENV__ = { version: '0.7.38' };
    served.mockResolvedValue(Response.json({ version: '0.7.39' }));
    const status = await loadAdminSystemStatus();
    expect(served).toHaveBeenCalledWith('/frontend-version', expect.objectContaining({ cache: 'no-store' }));
    expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status?frontend_version=0.7.39', expect.anything());
    expect(status.frontendVersion).toBe('0.7.39');
  });

  it('falls back to the loaded version when the frontend route cannot be read', async () => {
    window.__WEAVE_INGEST_ENV__ = { version: '0.7.38' };
    served.mockResolvedValue(new Response('not found', { status: 404 }));
    expect((await loadAdminSystemStatus()).frontendVersion).toBe('0.7.38');
  });

  it('sends the frontend version along when it is known', async () => {
    window.__WEAVE_INGEST_ENV__ = { version: '0.7.38+build.1' };
    await loadAdminSystemStatus(true);
    expect(api).toHaveBeenCalledWith('/api/v1/auth/admin/system-status?refresh=true&frontend_version=0.7.38%2Bbuild.1', expect.anything());
  });

  it('leaves out unknown and malformed versions (the backend would answer 422)', async () => {
    await loadAdminSystemStatus();
    window.__WEAVE_INGEST_ENV__ = { version: 'not a version' };
    await loadAdminSystemStatus();
    expect(api.mock.calls.map(([path]) => path)).toEqual(['/api/v1/auth/admin/system-status', '/api/v1/auth/admin/system-status']);
  });
});
