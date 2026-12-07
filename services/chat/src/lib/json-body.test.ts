import { afterEach, describe, expect, it, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { JSON_BODY_MAX_BYTES, readJsonBody } from '@/lib/json-body';
import { POST as login } from '@/app/api/session/login/route';

function chunkedBody(chunks: Uint8Array[], onPull?: () => void): ReadableStream<Uint8Array> {
  let index = 0;
  return new ReadableStream<Uint8Array>({
    pull(controller) {
      onPull?.();
      if (index < chunks.length) controller.enqueue(chunks[index++]);
      else controller.close();
    },
  }, { highWaterMark: 0 });
}

function postRequest(body: BodyInit, headers: Record<string, string> = {}): NextRequest {
  return new NextRequest('http://localhost/api/session/login', {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body,
    duplex: 'half',
  } as ConstructorParameters<typeof NextRequest>[1]);
}

describe('readJsonBody', () => {
  it('parses a body at exactly the cap', async () => {
    const payload = JSON.stringify({ token: 'x'.repeat(100) });
    const result = await readJsonBody(postRequest(payload), payload.length);
    expect(result).toEqual({ ok: true, value: { token: 'x'.repeat(100) } });
  });

  it('refuses a declared Content-Length above the cap without reading the body', async () => {
    let pulls = 0;
    const body = chunkedBody([new TextEncoder().encode('{}')], () => pulls++);
    const result = await readJsonBody(postRequest(body, { 'content-length': String(JSON_BODY_MAX_BYTES + 1) }), JSON_BODY_MAX_BYTES);
    expect(result).toEqual({ ok: false, tooLarge: true });
    expect(pulls).toBe(0);
  });

  it('stops reading a chunked body as soon as it crosses the cap', async () => {
    const chunk = new Uint8Array(16 * 1024).fill(0x20);
    let pulls = 0;
    // 1000 chunks = 16 MiB if read to the end.
    const body = chunkedBody(Array.from({ length: 1000 }, () => chunk), () => pulls++);
    const result = await readJsonBody(postRequest(body), JSON_BODY_MAX_BYTES);
    expect(result).toEqual({ ok: false, tooLarge: true });
    expect(pulls).toBeLessThan(10);
  });

  it('reports malformed JSON as invalid, not too large', async () => {
    expect(await readJsonBody(postRequest('{nope'), JSON_BODY_MAX_BYTES)).toEqual({ ok: false, tooLarge: false });
  });
});

describe('POST /api/session/login body cap', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('answers 413 for an oversized unauthenticated body and never calls Weave-API', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    const oversized = JSON.stringify({ token: 'x'.repeat(JSON_BODY_MAX_BYTES) });

    const res = await login(postRequest(oversized));

    expect(res.status).toBe(413);
    expect((await res.json()).kind).toBe('validation_error');
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
