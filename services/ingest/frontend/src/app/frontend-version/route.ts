// The release this frontend serves right now (ARG/ENV WEAVE_VERSION), as JSON.
//
// /runtime-env.js carries the same value, but only once per page load: an
// admin tab left open across an update would keep reporting the old version
// and the version check (src/lib/system-status.ts) would flag a mismatch that
// a reload fixes. The status polling asks here instead, every time.

export const dynamic = 'force-dynamic';

export async function GET() {
  const version = process.env.WEAVE_VERSION?.trim() || null;
  return Response.json({ version }, { headers: { 'Cache-Control': 'no-store' } });
}
