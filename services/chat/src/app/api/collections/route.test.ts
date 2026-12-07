import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { GET } from '@/app/api/collections/route';
import { sessionCookieName } from '@/lib/session';

const TOKEN = 'wt_session_cookie_secret_value';

function collectionsRequest({ withCookie = true }: { withCookie?: boolean } = {}): NextRequest {
  const headers: Record<string, string> = {};
  if (withCookie) headers.cookie = `${sessionCookieName()}=${TOKEN}`;
  return new NextRequest('http://localhost/api/collections', { headers });
}

async function expectNoTokenLeak(res: Response): Promise<void> {
  expect(await res.clone().text()).not.toContain(TOKEN);
  expect([...res.headers.values()].join('\n')).not.toContain(TOKEN);
}

describe('GET /api/collections', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('answers 401 without calling fetch when the session cookie is missing', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await GET(collectionsRequest({ withCookie: false }));

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('relays the collections with Cache-Control: no-store, using the cookie token as the Bearer header', async () => {
    const collections = [{ slug: 'hr', name: 'HR', description: null, public: false }];
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/collections');
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
      return new Response(JSON.stringify(collections), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await GET(collectionsRequest());

    expect(res.status).toBe(200);
    expect(res.headers.get('cache-control')).toBe('no-store');
    await expectNoTokenLeak(res);
    expect(await res.json()).toEqual(collections);
  });

  it.each([
    [401, 401],
    [404, 502],
    [500, 502],
  ])('maps an upstream %i to %i', async (upstream, expected) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), { status: upstream })));

    const res = await GET(collectionsRequest());

    expect(res.status).toBe(expected);
    expect(res.headers.get('cache-control')).toBe('no-store');
    await expectNoTokenLeak(res);
  });

  it('maps a network failure to 502', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed: ECONNREFUSED'); }));

    const res = await GET(collectionsRequest());

    expect(res.status).toBe(502);
    expect(res.headers.get('cache-control')).toBe('no-store');
    await expectNoTokenLeak(res);
  });
});
