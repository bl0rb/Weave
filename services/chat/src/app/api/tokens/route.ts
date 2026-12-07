import { NextResponse } from 'next/server';
import type { NextRequest } from 'next/server';
import { requireSessionCredential } from '@/lib/require-session';
import { NO_STORE_HEADERS, weaveApiFetch } from '@/lib/weave-api-server';
import { errorForHttpStatus, errorForNetworkFailure } from '@/lib/errors';
import { rejectCrossSiteRequest } from '@/lib/request-guard';
import { JSON_BODY_MAX_BYTES, readJsonBody } from '@/lib/json-body';

/**
 * GET/POST /api/tokens — proxies Weave-API's self-service personal API
 * tokens (GET/POST /v1/me/tokens). Weave-API only lets a signed-in
 * session manage tokens, never a bearer token; the upstream 403 for a
 * token login is passed through so the dialog can explain it.
 */
async function forward(request: NextRequest, init?: RequestInit): Promise<NextResponse> {
  const session = requireSessionCredential(request);
  if ('response' in session) return session.response;
  try {
    const response = await weaveApiFetch('/v1/me/tokens', session.credential, init);
    const body = await response.json().catch(() => null);
    if (response.ok) return NextResponse.json(body, { status: response.status, headers: NO_STORE_HEADERS });
    const status = response.status >= 500 ? 502 : response.status;
    return NextResponse.json(errorForHttpStatus(status, typeof body?.detail === 'string' ? body.detail : null), { status, headers: NO_STORE_HEADERS });
  } catch (cause) {
    return NextResponse.json(errorForNetworkFailure(cause), { status: 502, headers: NO_STORE_HEADERS });
  }
}

export async function GET(request: NextRequest): Promise<NextResponse> {
  return forward(request);
}

export async function POST(request: NextRequest): Promise<NextResponse> {
  const forbidden = rejectCrossSiteRequest(request, { json: true });
  if (forbidden) return forbidden;
  const parsed = await readJsonBody(request, JSON_BODY_MAX_BYTES);
  if (!parsed.ok && parsed.tooLarge) return NextResponse.json(errorForHttpStatus(422, null), { status: 413, headers: NO_STORE_HEADERS });
  const payload = parsed.ok ? parsed.value : {};
  return forward(request, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
}
