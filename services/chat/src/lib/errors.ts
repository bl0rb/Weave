/**
 * Central place that turns "something went wrong talking to Weave-API"
 * into one understandable sentence (`chat.error.<kind>`) — never a raw status code, a
 * stack trace, or an upstream `detail` string shown as if it were meant
 * for an end user. Pure and isomorphic (no fetch, no cookies) so it is
 * usable from Route Handlers, client components, and plain unit tests
 * alike.
 *
 * The raw `detail` (Weave-API's own `HTTPException.detail`, or an
 * in-stream `error` event's `detail`) is still carried on `MappedError`
 * for anyone building a developer-facing view (this UI's Trace panel) —
 * it is just never interpolated into `message` itself.
 */

import { translateDefault } from '@/i18n/messages';

export type ErrorKind =
  | 'invalid_token'
  | 'auth_expired'
  | 'no_access'
  | 'gateway_unreachable'
  | 'rate_limited'
  | 'conversation_not_found'
  | 'conversation_bot_mismatch'
  | 'validation_error'
  | 'rejected'
  | 'stream_interrupted'
  | 'stream_error'
  | 'unknown';

export interface MappedError {
  kind: ErrorKind;
  /** German fallback for callers without a locale (API answers, logs); the UI
   * renders `chat.error.<kind>` in its own language instead. */
  message: string;
  /** Raw upstream detail, if any — for a developer/trace view only. */
  detail: string | null;
  /** A chat turn that failed at Weave-Runtime: the conversation Weave-API
   * already stored it in (new for a first turn). The fallback and a retry
   * continue it instead of starting another one. */
  conversationId?: string;
}

/** `conversation_not_found` only asks to resend: the failed turn is never
 * resent automatically (chat-app.tsx just clears `conversationId`). */
export function mappedError(kind: ErrorKind, detail: string | null = null): MappedError {
  return { kind, message: translateDefault(`chat.error.${kind}`), detail };
}

/**
 * Classifies an HTTP status Weave-API answered with into an `ErrorKind`.
 * `context: 'chat'` additionally distinguishes the two documented 4xx
 * outcomes specific to POST /v1/chat(/stream) — a plain conversation_id
 * (404, `ConversationNotFound`) vs. one that belongs to a different bot
 * (409, `ConversationBotMismatch`) — see Weave-API backend/app/api/chat.py.
 * Every other route only ever needs the generic classification.
 */
export function classifyHttpStatus(status: number, context?: 'chat'): ErrorKind {
  if (status === 401) return 'auth_expired';
  if (status === 429) return 'rate_limited';
  if (status === 422) return 'validation_error';
  if (context === 'chat' && status === 404) return 'conversation_not_found';
  if (context === 'chat' && status === 409) return 'conversation_bot_mismatch';
  if (status >= 500) return 'gateway_unreachable';
  if (status >= 400) return 'rejected';
  return 'unknown';
}

/** Weave-API's 403 detail for a non-admin without any knowledge-space grant
 * (backend/app/core/auth.py's `NO_KNOWLEDGE_ACCESS_DETAIL`) — taken over
 * verbatim, it is the only thing telling this 403 apart from any other. */
export const NO_KNOWLEDGE_ACCESS_DETAIL = 'No knowledge space access';

export function errorForHttpStatus(status: number, detail: string | null, context?: 'chat'): MappedError {
  if (status === 403 && detail === NO_KNOWLEDGE_ACCESS_DETAIL) return mappedError('no_access', detail);
  return mappedError(classifyHttpStatus(status, context), detail);
}

/** A `fetch()` to Weave-API itself threw (DNS failure, connection refused,
 * timeout, TLS error, ...) — there was no HTTP response at all. */
export function errorForNetworkFailure(cause: unknown): MappedError {
  const detail = cause instanceof Error ? cause.message : String(cause);
  return mappedError('gateway_unreachable', detail);
}

/** An in-band `{"type": "error", "detail": ...}` SSE event — the stream's
 * `200 OK` was already committed, so this is the only way Weave-Runtime's
 * own mid-generation failure can still reach a caller (see
 * contracts/internal-chat.md's "Fehlerverhalten"). */
export function errorForStreamEvent(detail: string): MappedError {
  return mappedError('stream_error', detail);
}

/** The stream's underlying connection ended with neither a `done` nor an
 * `error` event ever observed — a dropped connection, not a clean finish
 * and not a reported failure either. */
export function errorForInterruptedStream(): MappedError {
  return mappedError('stream_interrupted', null);
}
