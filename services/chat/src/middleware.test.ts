import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { middleware } from '@/middleware';
import { sessionCookieName } from '@/lib/session';

describe('middleware', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([
    ['/', 'http://localhost/login'],
    ['/?conversation=3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f', 'http://localhost/login?conversation=3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f'],
    ['/?conversation=..%2F..%2Fevil', 'http://localhost/login'],
    ['/?conversation=a&next=https://evil.com', 'http://localhost/login?conversation=a'],
  ])('sends a request for %s without a session to %s', (path, location) => {
    const res = middleware(new NextRequest(`http://localhost${path}`));
    expect(res.status).toBe(307);
    expect(res.headers.get('location')).toBe(location);
  });

  it('lets a request with a session cookie through', () => {
    const res = middleware(
      new NextRequest('http://localhost/?conversation=conv-1', { headers: { cookie: `${sessionCookieName()}=x` } }),
    );
    expect(res.headers.get('location')).toBeNull();
  });

  it('behind an https APP_BASE_URL reads only the __Host- prefixed cookie', () => {
    vi.stubEnv('APP_BASE_URL', 'https://chat.example.com');
    const prefixed = middleware(new NextRequest('http://localhost/', { headers: { cookie: '__Host-weave_api_token=x' } }));
    expect(prefixed.headers.get('location')).toBeNull();
    const plain = middleware(new NextRequest('http://localhost/', { headers: { cookie: 'weave_api_token=x' } }));
    expect(plain.headers.get('location')).toBe('http://localhost/login');
  });
});
