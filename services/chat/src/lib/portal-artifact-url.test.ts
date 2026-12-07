// The chat loads no image but release artifacts, and only
// through its own same-origin proxy route.
import { describe, expect, it } from 'vitest';
import { externalImageHref, proxiedImageUrls, toProxiedImageUrl } from '@/lib/portal-artifact-url';

const RELEASE = '3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f';

describe('toProxiedImageUrl', () => {
  it.each([
    [`https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/Big%20Diagram.png`, `/api/portal-artifacts/${RELEASE}/Big%20Diagram.png`],
    [`/api/v1/portal/releases/${RELEASE}/artifacts/a.png`, `/api/portal-artifacts/${RELEASE}/a.png`],
    // A foreign host on an artifact path still never gets the request.
    [`https://attacker.example/api/v1/portal/releases/${RELEASE}/artifacts/a.png?d=secret`, `/api/portal-artifacts/${RELEASE}/a.png`],
  ])('proxies the release artifact %s', (url, proxied) => {
    expect(toProxiedImageUrl(url)).toBe(proxied);
  });

  it.each([
    'https://attacker.example/pixel.gif?d=Gehalt',
    'http://ingest.example/api/v1/portal/releases/rel-1/artifacts/diagram.png',
    // Dot segments would leave /api/portal-artifacts for another route.
    `https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/..`,
    `https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/%2e%2e`,
    `https://ingest.example/api/v1/portal/releases/..%2F..%2Flogout/artifacts/a.png`,
    `https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/a%2F..%2F..%2Flogout`,
    `https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/a%5Cb.png`,
    `https://ingest.example/api/v1/portal/releases/${RELEASE}/artifacts/%E0%A4%A`,
    `https://attacker.example/?u=/api/v1/portal/releases/${RELEASE}/artifacts/a.png`,
    `https://attacker.example/x#/api/v1/portal/releases/${RELEASE}/artifacts/a.png`,
    `javascript:/api/v1/portal/releases/${RELEASE}/artifacts/a.png`,
    'data:image/png;base64,AAAA',
    '',
  ])('refuses %s', (url) => {
    expect(toProxiedImageUrl(url)).toBeNull();
  });
});

describe('externalImageHref / proxiedImageUrls', () => {
  it('offers only absolute http(s) URLs as a link', () => {
    expect(externalImageHref('https://attacker.example/p.gif')).toBe('https://attacker.example/p.gif');
    expect(externalImageHref('javascript:alert(1)')).toBeNull();
    expect(externalImageHref('/relative.png')).toBeNull();
  });

  it('keeps only proxied artifacts, deduplicated', () => {
    const artifact = `/api/v1/portal/releases/${RELEASE}/artifacts/a.png`;
    expect(proxiedImageUrls([artifact, `https://ingest.example${artifact}`, 'https://attacker.example/p.gif'])).toEqual([
      `/api/portal-artifacts/${RELEASE}/a.png`,
    ]);
  });
});
