import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { POST } from '@/app/api/chat/route';
import { sessionCookieName } from '@/lib/session';

const TOKEN = 'wt_session_cookie_secret_value';
const BODY = { bot_id: 'hr', message: 'Wie viele Urlaubstage habe ich?' };

function chatRequest({ withCookie = true }: { withCookie?: boolean } = {}): NextRequest {
  const headers: Record<string, string> = { 'content-type': 'application/json' };
  if (withCookie) headers.cookie = `${sessionCookieName()}=${TOKEN}`;
  return new NextRequest('http://localhost/api/chat', { method: 'POST', headers, body: JSON.stringify(BODY) });
}

async function expectNoStoreAndNoTokenLeak(res: Response): Promise<void> {
  expect(res.headers.get('cache-control')).toBe('no-store');
  expect(await res.clone().text()).not.toContain(TOKEN);
  expect([...res.headers.values()].join('\n')).not.toContain(TOKEN);
}

describe('POST /api/chat', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('answers 401 without calling fetch when the session cookie is missing', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(chatRequest({ withCookie: false }));

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('relays the answer with the cookie token as the Bearer header', async () => {
    const answer = { conversation_id: 'c1', answer: '30 Tage.', sources: [] };
    const fetchMock = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      expect(String(input)).toBe('http://localhost:8004/v1/chat');
      expect(init?.method).toBe('POST');
      expect(JSON.parse(init!.body as string)).toEqual(BODY);
      expect((init?.headers as Record<string, string>).Authorization).toBe(`Bearer ${TOKEN}`);
      return new Response(JSON.stringify(answer), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(chatRequest());

    expect(res.status).toBe(200);
    await expectNoStoreAndNoTokenLeak(res);
    expect(await res.json()).toEqual(answer);
  });

  it.each([
    [401, 401, 'auth_expired'],
    [404, 404, 'conversation_not_found'],
    [500, 502, 'gateway_unreachable'],
  ])('maps an upstream %i to %i (%s)', async (status, expected, kind) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), { status })));

    const res = await POST(chatRequest());

    expect(res.status).toBe(expected);
    await expectNoStoreAndNoTokenLeak(res);
    expect((await res.json()).kind).toBe(kind);
  });

  it('passes the conversation id of a turn that failed at Weave-Runtime on to the client', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'nope' }), {
      status: 502, headers: { 'x-conversation-id': 'conv-9' },
    })));

    const res = await POST(chatRequest());

    expect(res.status).toBe(502);
    expect((await res.json()).conversationId).toBe('conv-9');
  });

  it('maps a network failure to 502', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed: ECONNREFUSED'); }));

    const res = await POST(chatRequest());

    expect(res.status).toBe(502);
    await expectNoStoreAndNoTokenLeak(res);
  });
});
