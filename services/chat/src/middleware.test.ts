import { describe, expect, it } from 'vitest';
import { NextRequest } from 'next/server';
import { middleware } from '@/middleware';
import { SESSION_COOKIE_NAME } from '@/lib/session';

describe('middleware', () => {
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
      new NextRequest('http://localhost/?conversation=conv-1', { headers: { cookie: `${SESSION_COOKIE_NAME}=x` } }),
    );
    expect(res.headers.get('location')).toBeNull();
  });
});
