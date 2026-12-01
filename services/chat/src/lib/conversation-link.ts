/**
 * `/?conversation=<id>` -- the desktop app's "Im Web öffnen" link -- has to
 * survive a detour through /login (middleware.ts, login-form.tsx and the SSO
 * start/callback routes). Only the conversation id is carried, never a
 * generic return URL, so none of those steps can become an open redirect.
 */
export const CONVERSATION_PARAM = 'conversation';

// Conversation ids are UUIDs (Weave-API); this stays deliberately a little
// wider than that but never admits anything that could change a URL's shape.
const CONVERSATION_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;

/** The id when it is shaped like a conversation id, otherwise `null`. */
export function safeConversationId(value: string | null | undefined): string | null {
  return value && CONVERSATION_ID_PATTERN.test(value) ? value : null;
}

/** The chat page path, opening `conversationId` when one is given. */
export function chatPath(conversationId: string | null): string {
  return conversationId ? `/?${new URLSearchParams({ [CONVERSATION_PARAM]: conversationId }).toString()}` : '/';
}
