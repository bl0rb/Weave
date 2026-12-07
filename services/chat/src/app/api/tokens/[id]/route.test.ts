import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { DELETE } from '@/app/api/tokens/[id]/route';
import { sessionCookieName } from '@/lib/session';

const TOKEN = 'wt_session_cookie_secret_value';
const params = () => ({ params: Promise.resolve({ id: 't/1' }) });

function deleteRequest({ withCookie = true }: { withCookie?: boolean } = {}): NextRequest {
  const headers: Record<string, string> = {};
  if (withCookie) headers.cookie = `${sessionCookieName()}=${TOKEN}`;
  return new NextRequest('http://localhost/api/tokens/t%2F1', { method: 'DELETE', headers });
}

async function expectNoStoreAndNoTokenLeak(res: Response): Promise<void> {
  expect(res.headers.get('cache-control')).toBe('no-store');
  expect(await res.clone().text()).not.toContain(TOKEN);
  expect([...res.headers.values()].join('\n')).not.toContain(TOKEN);
}

describe('DELETE /api/tokens/[id]', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('answers 401 without calling fetch when the session cookie is missing', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await DELETE(deleteRequest({ withCookie: false }), params());

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('relays a 204 for the encoded id with the cookie token as the Bearer header', async () => {
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/me/tokens/t%2F1');
      expect(init?.method).toBe('DELETE');
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
      return new Response(null, { status: 204 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await DELETE(deleteRequest(), params());

    expect(res.status).toBe(204);
    await expectNoStoreAndNoTokenLeak(res);
  });

  it.each([
    [401, 401],
    [404, 404],
    [500, 502],
  ])('maps an upstream %i to %i', async (status, expected) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), { status })));

    const res = await DELETE(deleteRequest(), params());

    expect(res.status).toBe(expected);
    await expectNoStoreAndNoTokenLeak(res);
  });

  it('maps a network failure to 502', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed: ECONNREFUSED'); }));

    const res = await DELETE(deleteRequest(), params());

    expect(res.status).toBe(502);
    await expectNoStoreAndNoTokenLeak(res);
  });
});
