// Every chat page carries a CSP whose img-src names only this
// origin and data: (the busy-tab favicon); Route Handlers keep their own
// headers (the artifact proxy's stricter sandbox CSP must not be replaced).
// The same rule adds framing protection, nosniff and a
// same-origin Referrer-Policy, and Next's X-Powered-By header is off.
import { describe, expect, it } from 'vitest';
import nextConfig from '../next.config';

async function pageHeaderRules() {
  const rules = await nextConfig.headers!();
  return rules.filter((rule) => rule.headers.some((header) => header.key === 'Content-Security-Policy'));
}

function headerValue(rule: { headers: { key: string; value: string }[] }, key: string) {
  return rule.headers.find((header) => header.key === key)?.value;
}

describe('next.config page CSP', () => {
  it('limits images to this origin and data: URLs and forbids framing', async () => {
    const rules = await pageHeaderRules();
    expect(rules).toHaveLength(1);
    const csp = headerValue(rules[0], 'Content-Security-Policy')!;
    expect(csp).toBe("img-src 'self' data:; frame-ancestors 'none'");
    // img-src must stay exactly as set here (no loosening).
    const directives = csp.split(';').map((directive) => directive.trim());
    expect(directives.filter((directive) => directive.startsWith('img-src'))).toEqual(["img-src 'self' data:"]);
  });

  it('sends nosniff and a same-origin Referrer-Policy with the pages', async () => {
    const [rule] = await pageHeaderRules();
    expect(headerValue(rule, 'X-Content-Type-Options')).toBe('nosniff');
    expect(headerValue(rule, 'Referrer-Policy')).toBe('same-origin');
  });

  it('disables the X-Powered-By header', () => {
    expect(nextConfig.poweredByHeader).toBe(false);
  });

  it('applies to every page but not to the API routes', async () => {
    const [rule] = await pageHeaderRules();
    // Next matches `source` as a path-to-regexp pattern; this one is a
    // plain regex group, so the same RegExp decides it.
    const pattern = new RegExp(`^${rule.source}$`);
    for (const page of ['/', '/login', '/login/sso', '/favicon.ico']) expect(pattern.test(page)).toBe(true);
    for (const route of ['/api/portal-artifacts/x/y', '/api/branding/assets/logo', '/api/chat']) expect(pattern.test(route)).toBe(false);
  });
});
