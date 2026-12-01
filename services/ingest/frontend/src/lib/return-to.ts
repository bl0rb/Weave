/** Placeholder origin used only to resolve a relative path; never navigated to. */
const BASE = 'http://return-to.invalid';

/**
 * A `?returnTo=` value as a same-origin path (`pathname + search + hash`), or
 * null. Resolved with the URL parser rather than string checks so values the
 * browser would read as another host (`//evil.com`, `/\evil.com`,
 * `/<tab>/evil.com`) are rejected.
 */
export function safeReturnTo(value: string | null): string | null {
  if (!value?.startsWith('/')) return null;
  let url: URL;
  try {
    url = new URL(value, BASE);
  } catch {
    return null;
  }
  // Dot segments can normalise to a leading `//` (`/.//evil.com`), which the
  // browser would again read as another host.
  if (url.origin !== BASE || url.pathname.startsWith('//')) return null;
  return `${url.pathname}${url.search}${url.hash}`;
}
