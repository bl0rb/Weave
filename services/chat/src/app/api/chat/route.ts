import { NextResponse } from 'next/server';
import type { NextRequest } from 'next/server';
import { requireSessionCredential } from '@/lib/require-session';
import { GatewayError, NO_STORE_HEADERS, weaveApiFetchJson } from '@/lib/weave-api-server';
import { errorForHttpStatus, errorForNetworkFailure } from '@/lib/errors';
import type { ChatRequestBody, ChatResponseBody } from '@/types/weave-api';
import { rejectCrossSiteRequest } from '@/lib/request-guard';
import { CHAT_BODY_MAX_BYTES, readJsonBody } from '@/lib/json-body';

/**
 * POST /api/chat — proxies Weave-API's non-streaming POST /v1/chat. The
 * UI's fallback path: used when the streaming turn (`/api/chat/stream`)
 * could not even be started (Weave-API or Weave-Runtime unreachable), never
 * as the default — see the chat client's own retry logic.
 */
export async function POST(request: NextRequest): Promise<NextResponse> {
  const forbidden = rejectCrossSiteRequest(request, { json: true });
  if (forbidden) return forbidden;
  const session = requireSessionCredential(request);
  if ('response' in session) return session.response;

  const parsed = await readJsonBody(request, CHAT_BODY_MAX_BYTES);
  if (!parsed.ok) return NextResponse.json(errorForHttpStatus(422, null), { status: parsed.tooLarge ? 413 : 400, headers: NO_STORE_HEADERS });
  const body = parsed.value as ChatRequestBody;

  if (!body || typeof body.bot_id !== 'string' || typeof body.message !== 'string' || !body.message.trim()) {
    return NextResponse.json(errorForHttpStatus(422, null), { status: 400, headers: NO_STORE_HEADERS });
  }

  try {
    const result = await weaveApiFetchJson<ChatResponseBody>('/v1/chat', session.credential, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    return NextResponse.json(result, { headers: NO_STORE_HEADERS });
  } catch (cause) {
    if (cause instanceof GatewayError) {
      const status = cause.kind === 'unauthorized' ? 401 : cause.status && cause.status < 500 ? cause.status : 502;
      // A turn that failed at Weave-Runtime is already stored in a
      // conversation: the client continues it on its next try.
      const error = errorForHttpStatus(cause.status ?? status, cause.detail, 'chat');
      return NextResponse.json(
        cause.conversationId ? { ...error, conversationId: cause.conversationId } : error,
        { status, headers: NO_STORE_HEADERS },
      );
    }
    return NextResponse.json(errorForNetworkFailure(cause), { status: 502, headers: NO_STORE_HEADERS });
  }
}
