import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { GET } from '@/app/api/auth/sso/callback/route';
import { sessionCookieName, sessionKindCookieName } from '@/lib/session';
import { ssoConversationCookieName, ssoPkceCookieName } from '@/lib/sso-pkce';

const VERIFIER = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk';

// Carries the PKCE verifier cookie /api/auth/sso/start would have set — the
// tests without one live in sec_chatapp_pkce.test.ts.
function callbackRequest(query = ''): NextRequest {
  return new NextRequest(`http://localhost/api/auth/sso/callback${query}`, {
    headers: { cookie: `${ssoPkceCookieName()}=${VERIFIER}` },
  });
}

/** The verifier cookie is cleared on every outcome; the session cookie only
 * on success. */
function expectNoSessionCookie(res: Response): void {
  expect(res.headers.get('set-cookie') ?? '').not.toContain(sessionCookieName());
}

describe('GET /api/auth/sso/callback', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('redirects to /login?error=missing_code without ever calling fetch when there is no code', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const res = await GET(callbackRequest());

    expect(res.status).toBe(307);
    expect(res.headers.get('location')).toBe('http://localhost:3000/login?error=missing_code');
    expect(fetchMock).not.toHaveBeenCalled();
    expectNoSessionCookie(res);
  });

  it(
    'on a successful exchange: calls POST /v1/auth/session/exchange SERVER-SIDE with the code, ' +
      'sets the session-kind httpOnly cookie, redirects to /, and the raw token never appears anywhere in the response',
    async () => {
      const TOKEN = 'sso-session-token-xyz';
      const expiresAt = new Date(Date.now() + 3600_000).toISOString();

      const fetchMock = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
        expect(String(url)).toBe('http://localhost:8004/v1/auth/session/exchange');
        expect(init?.method).toBe('POST');
        expect(JSON.parse(init!.body as string)).toEqual({ code: 'the-one-time-code', code_verifier: VERIFIER });
        return new Response(JSON.stringify({ session_token: TOKEN, expires_at: expiresAt }), {
          status: 200,
          headers: { 'content-type': 'application/json' },
        });
      });
      vi.stubGlobal('fetch', fetchMock);

      const res = await GET(callbackRequest('?code=the-one-time-code'));

      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(res.status).toBe(307);
      expect(res.headers.get('location')).toBe('http://localhost:3000/');

      const setCookie = res.headers.get('set-cookie') ?? '';
      expect(setCookie).toContain(`${sessionCookieName()}=${TOKEN}`);
      expect(setCookie).toContain(`${sessionKindCookieName()}=session`);
      expect(setCookie).toMatch(/HttpOnly/i);

      // The token must not be observable anywhere else in what the browser
      // gets back — no JSON body, no other header, no query string. Only
      // `set-cookie` (the real cookie) and Next's own internal
      // `x-middleware-set-cookie` (its middleware-forwarding mirror of the
      // very same Set-Cookie headers, stripped before this response ever
      // reaches a real browser) legitimately carry it.
      const rawBody = await res.clone().text();
      expect(rawBody).not.toContain(TOKEN);
      for (const [name, value] of res.headers.entries()) {
        if (name.toLowerCase() === 'set-cookie' || name.toLowerCase() === 'x-middleware-set-cookie') continue;
        expect(value).not.toContain(TOKEN);
      }
      expect(res.headers.get('location')).not.toContain(TOKEN);
    }
  );

  it.each([
    ['a valid conversation id', 'conv-1_A', 'http://localhost:3000/?conversation=conv-1_A'],
    ['an invalid conversation id', 'x%2F%2Fevil.com', 'http://localhost:3000/'],
  ])('after a login started with %s, redirects accordingly and clears that cookie', async (_label, cookieValue, location) => {
    const expiresAt = new Date(Date.now() + 3600_000).toISOString();
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ session_token: 'token', expires_at: expiresAt }), { status: 200 })),
    );

    const res = await GET(
      new NextRequest('http://localhost/api/auth/sso/callback?code=some-code', {
        headers: { cookie: `${ssoPkceCookieName()}=${VERIFIER}; ${ssoConversationCookieName()}=${cookieValue}` },
      }),
    );

    expect(res.headers.get('location')).toBe(location);
    expect(res.headers.get('set-cookie') ?? '').toMatch(new RegExp(`${ssoConversationCookieName()}=;[^,]*Max-Age=0`, 'i'));
  });

  it('redirects to /login?error=invalid_code when Weave-API rejects the code (unknown/expired/already used)', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ detail: 'invalid or expired code' }), { status: 400 }))
    );

    const res = await GET(callbackRequest('?code=bad-code'));

    expect(res.headers.get('location')).toBe('http://localhost:3000/login?error=invalid_code');
    expectNoSessionCookie(res);
  });

  it('redirects to /login?error=gateway_unreachable when Weave-API cannot be reached at all', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('fetch failed: ECONNREFUSED');
      })
    );

    const res = await GET(callbackRequest('?code=some-code'));

    expect(res.headers.get('location')).toBe('http://localhost:3000/login?error=gateway_unreachable');
    expectNoSessionCookie(res);
  });

  it('redirects to /login?error=invalid_code on a malformed (non-JSON / missing session_token) 200 response', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('not json', { status: 200 })));

    const res = await GET(callbackRequest('?code=some-code'));

    expect(res.headers.get('location')).toBe('http://localhost:3000/login?error=invalid_code');
  });

  it.each(['not-a-date', new Date(Date.now() - 60_000).toISOString()])(
    'does not set a session cookie for an invalid or expired exchange timestamp (%s)',
    async (expiresAt) => {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () => new Response(JSON.stringify({ session_token: 'token', expires_at: expiresAt }), { status: 200 })),
      );

      const res = await GET(callbackRequest('?code=some-code'));

      expect(res.headers.get('location')).toBe('http://localhost:3000/login?error=invalid_code');
      expectNoSessionCookie(res);
    },
  );

  it('redirects to the configured public origin, never to the internal host behind the proxy', async () => {
    // Behind the ingress `request.url` is http://localhost:3000 — sending the
    // browser there produced ERR_CONNECTION_REFUSED after the SSO handoff.
    vi.stubEnv('CHAT_APP_BASE_URL', 'https://chat.example.com');
    const expiresAt = new Date(Date.now() + 3600_000).toISOString();
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(JSON.stringify({ session_token: 'token', expires_at: expiresAt }), {
            status: 200,
            headers: { 'content-type': 'application/json' },
          })
      )
    );

    const res = await GET(callbackRequest('?code=the-one-time-code'));

    expect(res.headers.get('location')).toBe('https://chat.example.com/');
    // The https origin alone decides the prefixed names and Secure
    // (this request itself arrived over plain http).
    const cookies = res.headers.getSetCookie();
    expect(cookies).toHaveLength(3);
    expect(cookies[0]).toMatch(/^__Host-weave_api_token=token; Path=\/; .*; Secure;/);
    expect(cookies[1]).toMatch(/^__Host-weave_api_token_kind=session; Path=\/; .*; Secure;/);
    expect(cookies[2]).toMatch(/^__Secure-weave_sso_pkce=; Path=\/api\/auth\/sso; Max-Age=0; Secure;/);
    expect(cookies.join('\n')).not.toMatch(/Domain=/i);
  });
});
