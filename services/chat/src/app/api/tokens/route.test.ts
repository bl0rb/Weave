import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { GET, POST } from '@/app/api/tokens/route';
import { sessionCookieName } from '@/lib/session';

const TOKEN = 'wt_session_cookie_secret_value';
const CREATED = 'wt_freshly_created_personal_token';

function tokensRequest(method = 'GET', { withCookie = true }: { withCookie?: boolean } = {}): NextRequest {
  const headers: Record<string, string> = {};
  if (withCookie) headers.cookie = `${sessionCookieName()}=${TOKEN}`;
  if (method === 'POST') headers['content-type'] = 'application/json';
  return new NextRequest('http://localhost/api/tokens', {
    method,
    headers,
    body: method === 'POST' ? JSON.stringify({ label: 'Laptop' }) : undefined,
  });
}

async function expectNoStoreAndNoTokenLeak(res: Response): Promise<void> {
  expect(res.headers.get('cache-control')).toBe('no-store');
  expect(await res.clone().text()).not.toContain(TOKEN);
  expect([...res.headers.values()].join('\n')).not.toContain(TOKEN);
}

describe.each([
  ['GET', GET],
  ['POST', POST],
])('%s /api/tokens', (method, handler) => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('answers 401 without calling fetch when the session cookie is missing', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await handler(tokensRequest(method, { withCookie: false }));

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    [401, 401],
    [404, 404],
    [500, 502],
  ])('maps an upstream %i to %i', async (status, expected) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), { status })));

    const res = await handler(tokensRequest(method));

    expect(res.status).toBe(expected);
    await expectNoStoreAndNoTokenLeak(res);
  });

  it('maps a network failure to 502', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed: ECONNREFUSED'); }));

    const res = await handler(tokensRequest(method));

    expect(res.status).toBe(502);
    await expectNoStoreAndNoTokenLeak(res);
  });
});

describe('/api/tokens success', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('GET relays the token list with the cookie token as the Bearer header', async () => {
    const tokens = [{ id: 't1', label: 'Laptop', created_at: '2026-01-01T00:00:00Z', last_used_at: null }];
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/me/tokens');
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
      return new Response(JSON.stringify(tokens), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await GET(tokensRequest());

    expect(res.status).toBe(200);
    await expectNoStoreAndNoTokenLeak(res);
    expect(await res.json()).toEqual(tokens);
  });

  it('POST passes the created token through exactly once', async () => {
    const created = { id: 't2', label: 'Laptop', token: CREATED, created_at: '2026-01-01T00:00:00Z' };
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/me/tokens');
      expect(init?.method).toBe('POST');
      expect(JSON.parse(init!.body as string)).toEqual({ label: 'Laptop' });
      return new Response(JSON.stringify(created), { status: 201, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(tokensRequest('POST'));

    expect(res.status).toBe(201);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await expectNoStoreAndNoTokenLeak(res);
    const raw = await res.clone().text();
    expect(raw.split(CREATED)).toHaveLength(2);
    expect([...res.headers.values()].join('\n')).not.toContain(CREATED);
    expect(await res.json()).toEqual(created);
  });
});
