import type { NextConfig } from 'next';

// Intentionally no `env` block: WEAVE_API_BASE_URL is read live, per request,
// only inside server-only code (src/lib/weave-api-server.ts, imported
// exclusively by Route Handlers under src/app/api/** and the root layout's
// server-side branding fetch) — never by a 'use client' component. Next's compiler would otherwise freeze any
// process.env.<KEY> listed in `env` to whatever value was present at
// `next build` time, project-wide; that would defeat setting the target
// gateway URL at container start (see the docker-compose/Helm deployment).
// Nothing here needs to reach the browser at all: every call the UI makes
// goes to this same Next.js server first (see the Route Handlers), so
// there is no client-side API base URL, no CORS, and no way for
// WEAVE_API_BASE_URL — or the personal token stored server-side — to leak
// into a bundle shipped to the browser.
//
// Image sources: chat pages load images only from
// this origin (release artifacts via /api/portal-artifacts, branding assets
// via /api/branding) and as data: URLs (the busy-tab favicon, lib/busy-tab.ts).
// No other host — an image in a generated answer or a source must never make
// the reader's browser call out with conversation data in its URL. Fixed at
// build time on purpose: nothing here depends on the deployment. Route
// Handlers (/api/**) set their own headers (the artifact proxy a stricter
// CSP), so this one covers the pages only.
//
// Framing and sniffing: no other site may embed a chat
// page (clickjacking on a signed-in session), hence frame-ancestors 'none';
// nosniff and a same-origin Referrer-Policy complete the page headers. A
// script CSP is deliberately not set: it needs per-request nonces for Next's
// inline scripts.
const PAGE_CSP = "img-src 'self' data:; frame-ancestors 'none'";

const PAGE_HEADERS = [
  { key: 'Content-Security-Policy', value: PAGE_CSP },
  { key: 'X-Content-Type-Options', value: 'nosniff' },
  { key: 'Referrer-Policy', value: 'same-origin' },
];

const nextConfig: NextConfig = {
  poweredByHeader: false,
  async headers() {
    return [{ source: '/((?!api/).*)', headers: PAGE_HEADERS }];
  },
};

export default nextConfig;
