import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { DELETE, GET } from '@/app/api/conversations/[id]/route';
import { sessionCookieName } from '@/lib/session';

const TOKEN = 'wt_session_cookie_secret_value';
const params = () => ({ params: Promise.resolve({ id: 'conv/1' }) });

function conversationRequest(method = 'GET', { withCookie = true }: { withCookie?: boolean } = {}): NextRequest {
  const headers: Record<string, string> = {};
  if (withCookie) headers.cookie = `${sessionCookieName()}=${TOKEN}`;
  return new NextRequest('http://localhost/api/conversations/conv%2F1', { method, headers });
}

async function expectNoStoreAndNoTokenLeak(res: Response): Promise<void> {
  expect(res.headers.get('cache-control')).toBe('no-store');
  expect(await res.clone().text()).not.toContain(TOKEN);
  expect([...res.headers.values()].join('\n')).not.toContain(TOKEN);
}

function upstream(status: number) {
  return vi.fn(async () => (status === 204 ? new Response(null, { status }) : new Response(JSON.stringify({ detail: 'nope' }), { status })));
}

describe.each([
  ['GET', GET],
  ['DELETE', DELETE],
])('%s /api/conversations/[id]', (method, handler) => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('answers 401 without calling fetch when the session cookie is missing', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await handler(conversationRequest(method, { withCookie: false }), params());

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    [401, 401],
    [404, 404],
    [500, 502],
  ])('maps an upstream %i to %i', async (status, expected) => {
    vi.stubGlobal('fetch', upstream(status));

    const res = await handler(conversationRequest(method), params());

    expect(res.status).toBe(expected);
    await expectNoStoreAndNoTokenLeak(res);
  });

  it('maps a network failure to 502', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed: ECONNREFUSED'); }));

    const res = await handler(conversationRequest(method), params());

    expect(res.status).toBe(502);
    await expectNoStoreAndNoTokenLeak(res);
  });
});

describe('/api/conversations/[id] success', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('GET relays the conversation for the encoded id with the cookie token as the Bearer header', async () => {
    const conversation = { id: 'conv/1', bot_id: 'hr', messages: [{ role: 'user', content: 'Gehalt Meier?' }] };
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/conversations/conv%2F1');
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
      return new Response(JSON.stringify(conversation), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await GET(conversationRequest(), params());

    expect(res.status).toBe(200);
    await expectNoStoreAndNoTokenLeak(res);
    expect(await res.json()).toEqual(conversation);
  });

  it('DELETE relays a 204', async () => {
    const fetchMock = upstream(204);
    vi.stubGlobal('fetch', fetchMock);

    const res = await DELETE(conversationRequest('DELETE'), params());

    expect(res.status).toBe(204);
    expect(fetchMock).toHaveBeenCalledWith('http://localhost:8004/v1/conversations/conv%2F1', expect.objectContaining({ method: 'DELETE' }));
    await expectNoStoreAndNoTokenLeak(res);
  });
});
