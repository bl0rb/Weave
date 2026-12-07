/**
 * Reads a Route Handler's JSON request body with a hard byte cap.
 * `request.json()` buffers whatever the client sends, and Next.js applies no
 * body limit to Route Handlers, so one unauthenticated POST of a few hundred
 * MiB (e.g. to /api/session/login) could exhaust this process's memory.
 *
 * A declared `Content-Length` above the cap is refused before reading; a
 * chunked or understated body is counted while streaming and the read is
 * cancelled as soon as it crosses the cap.
 */

/** Login, locale, feedback, tokens: a few short fields. */
export const JSON_BODY_MAX_BYTES = 64 * 1024;
/**
 * Chat turns: Weave-API caps `message` at 8000 characters by default (at most
 * 6 bytes each as a JSON `\uXXXX` escape) plus a collections filter; the
 * margin leaves room for a raised upstream limit while still bounding memory.
 */
export const CHAT_BODY_MAX_BYTES = 256 * 1024;

export type JsonBody = { ok: true; value: unknown } | { ok: false; tooLarge: boolean };

export async function readJsonBody(request: Request, maxBytes: number): Promise<JsonBody> {
  const declared = Number(request.headers.get('content-length') ?? '');
  if (declared > maxBytes) return { ok: false, tooLarge: true };
  if (!request.body) return { ok: false, tooLarge: false };

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel().catch(() => undefined);
        return { ok: false, tooLarge: true };
      }
      chunks.push(value);
    }
  } catch {
    // Client aborted mid-body: same outcome as `request.json()` rejecting.
    return { ok: false, tooLarge: false };
  }

  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return { ok: true, value: JSON.parse(new TextDecoder().decode(bytes)) };
  } catch {
    return { ok: false, tooLarge: false };
  }
}
