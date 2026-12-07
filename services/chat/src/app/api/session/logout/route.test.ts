import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { POST } from '@/app/api/session/logout/route';
import { sessionCookieName, sessionKindCookieName } from '@/lib/session';

function logoutRequest(cookie?: string): NextRequest {
  const headers: Record<string, string> = {};
  if (cookie) headers.cookie = cookie;
  return new NextRequest('http://localhost/api/session/logout', { method: 'POST', headers });
}

describe('POST /api/session/logout', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('for a Personal-API-Token (bearer) session: clears this app\'s own cookie and never calls Weave-API at all', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(logoutRequest(`${sessionCookieName()}=wt_some_personal_token`));

    expect(res.status).toBe(200);
    expect(fetchMock).not.toHaveBeenCalled();
    const setCookie = res.headers.get('set-cookie') ?? '';
    expect(setCookie).toContain(`${sessionCookieName()}=;`);
    expect(setCookie).toContain(`${sessionKindCookieName()}=;`);
  });

  it('for an SSO-derived (session) credential: calls Weave-API\'s own POST /v1/auth/logout with the token as a Cookie header, then clears this app\'s own cookie', async () => {
    const fetchMock = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      expect(String(url)).toBe('http://localhost:8004/v1/auth/logout');
      expect(init?.method).toBe('POST');
      expect((init?.headers as Record<string, string>).Cookie).toBe('weave_api_session=sess-token-abc');
      return new Response(JSON.stringify({ status: 'ok' }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(
      logoutRequest(`${sessionCookieName()}=sess-token-abc; ${sessionKindCookieName()}=session`)
    );

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const setCookie = res.headers.get('set-cookie') ?? '';
    expect(setCookie).toContain(`${sessionCookieName()}=;`);
    expect(setCookie).toContain(`${sessionKindCookieName()}=;`);
  });

  it('behind https base URLs reads, forwards and clears only the prefixed names', async () => {
    vi.stubEnv('APP_BASE_URL', 'https://chat.example.com');
    vi.stubEnv('WEAVE_API_PUBLIC_BASE_URL', 'https://api.example.com');
    const fetchMock = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
      // Exactly the name Weave-API reads behind its own https public base URL.
      expect((init?.headers as Record<string, string>).Cookie).toBe('__Host-weave_api_session=sess-token-abc');
      return new Response(JSON.stringify({ status: 'ok' }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(logoutRequest('__Host-weave_api_token=sess-token-abc; __Host-weave_api_token_kind=session'));

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const cookies = res.headers.getSetCookie();
    expect(cookies[0]).toMatch(/^__Host-weave_api_token=; Path=\/; .*Max-Age=0; Secure;/);
    expect(cookies[1]).toMatch(/^__Host-weave_api_token_kind=; Path=\/; .*Max-Age=0; Secure;/);
  });

  it('still clears this app\'s own cookie even when the gateway logout call fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('fetch failed: ECONNREFUSED');
      })
    );

    const res = await POST(
      logoutRequest(`${sessionCookieName()}=sess-token-abc; ${sessionKindCookieName()}=session`)
    );

    expect(res.status).toBe(200);
    const setCookie = res.headers.get('set-cookie') ?? '';
    expect(setCookie).toContain(`${sessionCookieName()}=;`);
  });

  it('with no session cookie at all: still answers ok and never calls Weave-API', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await POST(logoutRequest());

    expect(res.status).toBe(200);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
