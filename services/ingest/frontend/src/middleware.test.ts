import { NextRequest } from 'next/server';
import { afterEach, expect, it, vi } from 'vitest';

import { middleware } from './middleware';

function policy(url: string, headers?: Record<string, string>): Map<string, string> {
  const csp = middleware(new NextRequest(url, { headers })).headers.get('Content-Security-Policy') ?? '';
  return new Map(csp.split('; ').map((part) => {
    const [name, ...values] = part.split(' ');
    return [name, values.join(' ')] as [string, string];
  }));
}

afterEach(() => vi.unstubAllEnvs());

it('allows images (branding assets, favicon) from the configured API origin', () => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', 'https://api.example/base/');
  const csp = policy('https://portal.example/login');
  expect(csp.get('img-src')).toBe("'self' data: blob: https://api.example");
  expect(csp.get('connect-src')).toBe("'self' https://api.example");
});

it('names the derived :8000 origin when no API URL is configured', () => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', '');
  expect(policy('http://portal.example/', { host: 'portal.example' }).get('img-src')).toBe("'self' data: blob: http://portal.example:8000");
});

function headersFor(url: string, headers?: Record<string, string>): Headers {
  return middleware(new NextRequest(url, { headers })).headers;
}

it('sets the full policy and every security header', () => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', 'https://api.example');
  const headers = headersFor('https://portal.example/');
  expect(headers.get('Content-Security-Policy')).toBe(
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    + "img-src 'self' data: blob: https://api.example; font-src 'self' data:; connect-src 'self' https://api.example; "
    + "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
  );
  expect(headers.get('X-Frame-Options')).toBe('DENY');
  expect(headers.get('X-Content-Type-Options')).toBe('nosniff');
  expect(headers.get('Referrer-Policy')).toBe('same-origin');
  expect(headers.get('Permissions-Policy')).toBe('geolocation=(), camera=(), microphone=()');
});

it('sends HSTS only over TLS, directly or behind a proxy that says so', () => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', '');
  const hsts = 'max-age=31536000; includeSubDomains';
  expect(headersFor('https://portal.example/').get('Strict-Transport-Security')).toBe(hsts);
  expect(headersFor('http://portal.example/', { 'x-forwarded-proto': 'https' }).get('Strict-Transport-Security')).toBe(hsts);
  expect(headersFor('http://portal.example/').get('Strict-Transport-Security')).toBeNull();
  expect(headersFor('https://portal.example/', { 'x-forwarded-proto': 'http' }).get('Strict-Transport-Security')).toBeNull();
});

it('accepts a plain host with port and a bracketed IPv6 literal for the derived origin', () => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', '');
  expect(policy('http://portal.example/', { 'x-forwarded-host': 'portal.example:3000' }).get('connect-src')).toBe("'self' http://portal.example:8000");
  expect(policy('http://portal.example/', { host: '[::1]:3000' }).get('connect-src')).toBe("'self' http://[::1]:8000");
});

// A forged host must not inject anything into the policy.
it.each(['x;sandbox', 'a b', 'x%3By', '*'])('keeps connect-src/img-src at self for X-Forwarded-Host %j', (forwarded) => {
  vi.stubEnv('WEAVE_INGEST_PUBLIC_API_URL', '');
  const headers = headersFor('http://portal.example/', { host: 'portal.example', 'x-forwarded-host': forwarded });
  const csp = headers.get('Content-Security-Policy') ?? '';
  expect(csp.split('; ')).toHaveLength(10);
  expect(csp).not.toContain('sandbox');
  expect(csp).not.toContain('%3B');
  const directives = policy('http://portal.example/', { host: 'portal.example', 'x-forwarded-host': forwarded });
  expect(directives.get('connect-src')).toBe("'self'");
  expect(directives.get('img-src')).toBe("'self' data: blob:");
});
