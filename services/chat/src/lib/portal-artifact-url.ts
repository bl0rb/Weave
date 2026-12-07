/**
 * The only images the chat ever loads: a released
 * document's own artifact, Weave-Ingest's
 * `{public_api_url}/api/v1/portal/releases/{releaseId}/artifacts/{filename}`
 * (Weave-Runtime hands it on host-less, as just that path), rewritten to this
 * app's own same-origin proxy route (`/api/portal-artifacts/{releaseId}/
 * {filename}`, see that route's own docstring) — the browser never talks to
 * Weave-Ingest or any other host for an image.
 *
 * Every other URL — an external host, a manipulated artifact URL whose
 * segments would leave the proxy route as dot segments, an encoded
 * separator — returns null: the caller shows it as a link, never as an
 * image. The host is ignored on purpose: only the path picks the artifact,
 * and the request always stays on this origin. The page CSP's `img-src`
 * (next.config.ts) enforces the same rule for anything rendered elsewhere.
 */
const RELEASE_ARTIFACT_PATH_RE = /\/api\/v1\/portal\/releases\/([^/]+)\/artifacts\/([^/]+)$/;
const UUID_RE = /^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$/i;
// The proxy route's own `isValidFilename`: one plain path segment.
const UNSAFE_FILENAME_RE = /[/\\?#\x00-\x1f\x7f]/;

export function toProxiedImageUrl(url: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(url, 'http://chat.invalid');
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  const match = RELEASE_ARTIFACT_PATH_RE.exec(parsed.pathname);
  if (!match) return null;
  let releaseId: string;
  let filename: string;
  try {
    releaseId = decodeURIComponent(match[1]);
    filename = decodeURIComponent(match[2]);
  } catch {
    return null;
  }
  if (!UUID_RE.test(releaseId)) return null;
  if (filename === '' || filename === '.' || filename === '..' || UNSAFE_FILENAME_RE.test(filename)) return null;
  return `/api/portal-artifacts/${releaseId}/${encodeURIComponent(filename)}`;
}

/** An image URL shown as a link instead: absolute http(s) only, else null. */
export function externalImageHref(url: string): string | null {
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null;
  } catch {
    return null;
  }
}

/** The proxied URLs of `images`, deduplicated; every other image is left out. */
export function proxiedImageUrls(images: string[]): string[] {
  const urls = images.map(toProxiedImageUrl).filter((url): url is string => url !== null);
  return Array.from(new Set(urls));
}
