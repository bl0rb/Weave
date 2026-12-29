// @vitest-environment jsdom
//
// A deliberate, scoped exception to this suite's otherwise jsdom-free setup
// (see vitest.config.ts's own docstring): the regression this guards
// against — chat-app.tsx's `sending` flag surviving a turn the user has
// since abandoned — is a real interaction between two event handlers and an
// in-flight `fetch`, not something a pure-function unit test could exercise
// without first pulling the turn-lifecycle state out of the component,
// which is a bigger refactor than this bug fix warrants. The
// `// @vitest-environment jsdom` pragma above opts ONLY this file into a DOM
// environment via React Testing Library; every other test in this suite
// still runs in plain Node.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ChatApp } from '@/components/chat/chat-app';
import { I18nProvider } from '@/i18n/provider';

const { replaceMock } = vi.hoisted(() => ({ replaceMock: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: replaceMock, refresh: vi.fn() }),
}));

const BOTS = [
  { id: 'bot-a', name: 'Bot A', description: null, retrieval: { enabled: false } },
  { id: 'bot-b', name: 'Bot B', description: null, retrieval: { enabled: false } },
];

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });
}

describe('ChatApp turn lifecycle', () => {
  beforeEach(() => {
    // jsdom does not implement matchMedia; ThemeToggle (rendered inside the
    // Rail) reads it on mount to pick a default theme.
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);

    // jsdom does not implement scrollIntoView either; MessageList calls it
    // on message-list changes to keep the transcript scrolled down.
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('re-enables the composer after switching bots mid-turn, instead of leaving it locked forever', async () => {
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse([]));
      if (url.endsWith('/api/chat/stream')) {
        // Simulates a turn that never finishes -- the only code path that
        // can still clear `sending` is the fix under test (handleSelectBot
        // resetting it directly), never handleSend's own `finally` block,
        // since that block's guard (`activeTurnRef.current === turnId`)
        // will never match again once the turn is abandoned.
        return new Promise<Response>(() => {});
      }
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);

    await screen.findByRole('option', { name: 'Bot A' });

    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'Erste Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));

    // The turn is now in flight -- the composer must be locked, matching
    // the component's own `disabled={sending}`.
    await waitFor(() => expect(textarea.disabled).toBe(true));

    // Abandon it: switch to the other bot while the first turn is still
    // pending, exactly the sequence FINDING 1 describes.
    fireEvent.change(screen.getByLabelText('Assistent'), { target: { value: 'bot-b' } });

    await waitFor(() => expect(textarea.disabled).toBe(false));

    // And sending must genuinely work again, not just look unlocked.
    fireEvent.change(textarea, { target: { value: 'Zweite Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));

    await waitFor(() => {
      const streamCalls = fetchMock.mock.calls.filter(([req]) => String(req).endsWith('/api/chat/stream'));
      expect(streamCalls.length).toBe(2);
    });
  });

  it('shows the still-working indicator after 30s of silence mid-stream, even once content has already arrived', async () => {
    // Regression test for the gap where armSlowTimer's 30s idle check was
    // only ever surfaced by message-bubble.tsx's empty-content branch — so
    // it silently stopped showing anything the moment the first delta of
    // an incrementally-streamed answer (the actual long-running n8n-agent
    // case) arrived. Uses fake timers to advance past the 30s threshold
    // without a real wait, and a ReadableStream that emits one delta and
    // then simply never closes, exactly like a live n8n run mid tool-call.
    // `shouldAdvanceTime` lets the fake clock tick forward alongside real
    // wall-clock time (so `vi.waitFor`'s own polling still progresses),
    // while `vi.advanceTimersByTimeAsync` below still lets us jump the 30s
    // idle threshold instantly instead of actually waiting for it.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
        const url = String(input);
        if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
        if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse([]));
        if (url.endsWith('/api/chat/stream')) {
          const encoder = new TextEncoder();
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(encoder.encode('data: {"type":"delta","text":"Hallo"}\n\n'));
              // Deliberately never closed/enqueued again -- simulates a
              // multi-minute gap between tool-call deltas.
            },
          });
          return Promise.resolve(
            new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } })
          );
        }
        throw new Error(`unexpected fetch to ${url}`);
      });
      vi.stubGlobal('fetch', fetchMock);

      render(<ChatApp />);

      const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
      fireEvent.change(textarea, { target: { value: 'Erste Frage' } });
      fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));

      await vi.waitFor(() => expect(screen.getByText('Hallo')).toBeTruthy());

      // Not yet -- fewer than 30s of silence have passed since the delta.
      expect(screen.queryByText('Der Assistent arbeitet noch …')).toBeNull();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });

      expect(
        screen.getByText((_, element) => element?.textContent === 'Der Assistent arbeitet noch …')
      ).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows the latest status message as a progress line, then clears it once real content arrives', async () => {
    // A
    // transient progress line replaces the ordinary placeholder while an
    // agent-mode turn's research runs, and disappears once the first
    // `delta` of the actual answer arrives.
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse([]));
      if (url.endsWith('/api/chat/stream')) {
        const encoder = new TextEncoder();
        const stream = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(
              encoder.encode(
                'data: {"type":"status","stage":"researching","agent_id":"it-support","agent_name":"IT Support","state":null,"message":"IT Support wird durchsucht"}\n\n'
              )
            );
            // A real, deliberately generous macrotask gap before the delta
            // arrives -- long enough that `vi.waitFor`'s own polling below
            // is guaranteed to observe the progress-line render before it
            // is replaced, rather than racing a same-tick batch of both
            // state updates.
            await new Promise((resolve) => setTimeout(resolve, 200));
            controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort"}\n\n'));
          },
        });
        return Promise.resolve(
          new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } })
        );
      }
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);

    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'IT-Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));

    // Both a screen-reader-only span and a visible one carry this exact
    // text while it's showing (see message-bubble.tsx's own placeholder
    // branch) -- assert presence via getAllByText rather than getByText,
    // which would otherwise throw on more than one match.
    await vi.waitFor(() => expect(screen.getAllByText('IT Support wird durchsucht').length).toBeGreaterThan(0));

    await vi.waitFor(() => expect(screen.getByText('Antwort')).toBeTruthy());
    expect(screen.queryByText('IT Support wird durchsucht')).toBeNull();
  });

  it('re-enables the composer after starting a new conversation mid-turn', async () => {
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse([]));
      if (url.endsWith('/api/chat/stream')) return new Promise<Response>(() => {});
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);

    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'Erste Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));
    await waitFor(() => expect(textarea.disabled).toBe(true));

    // "Neues Gespräch" only becomes clickable once there is at least one
    // message -- handleSend already added the user + pending assistant
    // message by this point.
    fireEvent.click(screen.getByRole('button', { name: /Neues Gespräch/ }));

    await waitFor(() => expect(textarea.disabled).toBe(false));
  });
});

const COLLECTIONS = [
  { slug: 'legal-2026', name: 'Legal 2026', description: null, public: false },
  { slug: 'hr-docs', name: 'HR Docs', description: null, public: false },
];

describe('ChatApp collection filter', () => {
  beforeEach(() => {
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  function mockFetch() {
    return vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse(COLLECTIONS));
      // The turn's outcome is irrelevant to these tests — only the request
      // body sent to /api/chat/stream is under test — so it is left
      // pending forever, exactly like the lifecycle tests above.
      if (url.endsWith('/api/chat/stream')) return new Promise<Response>(() => {});
      throw new Error(`unexpected fetch to ${url}`);
    });
  }

  async function sendMessage(fetchMock: ReturnType<typeof mockFetch>, text: string) {
    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: text } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([req]) => String(req).endsWith('/api/chat/stream'))).toBe(true);
    });
    const [, init] = fetchMock.mock.calls.find(([req]) => String(req).endsWith('/api/chat/stream'))!;
    return JSON.parse(init!.body as string);
  }

  it('sends the composer scope-picker selection as the request filter', async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.click(screen.getByRole('button', { name: /Alle Bereiche/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /Legal 2026/ }));

    const body = await sendMessage(fetchMock, 'Was gilt hier?');
    expect(body.collections).toEqual(['legal-2026']);
  });

  it('sends no collections field at all when the selection is empty', async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });

    const body = await sendMessage(fetchMock, 'Was gilt hier?');
    expect(body).not.toHaveProperty('collections');
  });

  it('offers "Auswahl zurücksetzen & neu fragen" on a filter_excluded_all guard, which clears the selection and resends the same question', async () => {
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse(COLLECTIONS));
      if (url.endsWith('/api/chat/stream')) {
        const body = JSON.parse((init!.body as string) ?? '{}');
        const encoder = new TextEncoder();
        // The first call (filtered to a scope that excludes everything)
        // comes back guard-triggered; the retry (no `collections` field at
        // all) comes back with a real answer -- exactly the fix this
        // action is supposed to offer.
        const guardTriggered = !!body.collections;
        const trace = {
          type: 'trace',
          trace: {
            intent: 'faq', confidence: 1, needs_retrieval: true, needs_tool: false,
            retrieval: null, model: null, router_mode: 'llm', timings_ms: {},
            guard: { triggered: guardTriggered, reason: guardTriggered ? 'filter_excluded_all' : null },
            n8n: null, agent: null,
          },
        };
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify(trace)}\n\n`));
            if (!guardTriggered) controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort"}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"sources","sources":[]}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"done"}\n\n'));
            controller.close();
          },
        });
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
      }
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.click(screen.getByRole('button', { name: /Alle Bereiche/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /Legal 2026/ }));

    await sendMessage(fetchMock, 'Was gilt hier?');

    const resetButton = await screen.findByRole('button', { name: /Auswahl zurücksetzen & neu fragen/ });
    fireEvent.click(resetButton);

    await waitFor(() => expect(screen.getByText('Antwort')).toBeTruthy());

    const streamCalls = fetchMock.mock.calls.filter(([req]) => String(req).endsWith('/api/chat/stream'));
    expect(streamCalls).toHaveLength(2);
    const secondBody = JSON.parse(streamCalls[1][1]!.body as string);
    expect(secondBody).not.toHaveProperty('collections');
    expect(secondBody.message).toBe('Was gilt hier?');

    // The scope picker itself must reflect the cleared selection too.
    expect(screen.getByRole('button', { name: /Alle Bereiche/ })).toBeTruthy();
  });

  it('resends the question behind the clicked guard banner, not the last question asked', async () => {
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse(COLLECTIONS));
      if (url.endsWith('/api/chat/stream')) {
        const body = JSON.parse((init!.body as string) ?? '{}');
        const encoder = new TextEncoder();
        // Only the first question, filtered, is excluded by the scope.
        const guardTriggered = !!body.collections && body.message === 'Erste Frage';
        const trace = {
          type: 'trace',
          trace: {
            intent: 'faq', confidence: 1, needs_retrieval: true, needs_tool: false,
            retrieval: null, model: null, router_mode: 'llm', timings_ms: {},
            guard: { triggered: guardTriggered, reason: guardTriggered ? 'filter_excluded_all' : null },
            n8n: null, agent: null,
          },
        };
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify(trace)}\n\n`));
            if (!guardTriggered) controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort"}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"sources","sources":[]}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"done"}\n\n'));
            controller.close();
          },
        });
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
      }
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    const streamBodies = () =>
      fetchMock.mock.calls
        .filter(([req]) => String(req).endsWith('/api/chat/stream'))
        .map(([, init]) => JSON.parse(init!.body as string));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.click(screen.getByRole('button', { name: /Alle Bereiche/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /Legal 2026/ }));

    await sendMessage(fetchMock, 'Erste Frage');
    const resetButton = await screen.findByRole('button', { name: /Auswahl zurücksetzen & neu fragen/ });

    fireEvent.change(screen.getByPlaceholderText('Nachricht schreiben…'), { target: { value: 'Zweite Frage' } });
    const sendButton = screen.getByRole('button', { name: 'Nachricht senden' }) as HTMLButtonElement;
    await waitFor(() => expect(sendButton.disabled).toBe(false));
    fireEvent.click(sendButton);
    await waitFor(() => expect(screen.getByText('Antwort')).toBeTruthy());

    fireEvent.click(resetButton);
    await waitFor(() => expect(streamBodies()).toHaveLength(3));
    expect(streamBodies()[2].message).toBe('Erste Frage');
    expect(streamBodies()[2]).not.toHaveProperty('collections');
  });

  // Open questions ("Offen: …" + "Weitersuchen") are no longer offered, even
  // when a trace still carries them; a follow-up keeps the composer's filter.
  it('offers no open questions or Weitersuchen and sends follow-ups with the selection', async () => {
    const openQuestion = 'Wer muss die Kündigung unterschreiben?';
    const followUp = 'Ab wann läuft die Probezeit?';
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse(COLLECTIONS));
      if (url.endsWith('/api/chat/stream')) {
        const encoder = new TextEncoder();
        const trace = {
          intent: 'knowledge', confidence: 1, needs_retrieval: true, needs_tool: false,
          retrieval: null, model: 'fake-chat', router_mode: 'rules', timings_ms: {}, guard: null, n8n: null, agent: null,
        };
        const closing = { ...trace, suggestions: { follow_ups: [followUp], open_questions: [openQuestion] } };
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: 'trace', trace })}\n\n`));
            controller.enqueue(encoder.encode('data: {"type":"delta","text":"Drei Monate, in der Probezeit zwei Wochen."}\n\n'));
            controller.enqueue(encoder.encode(`data: ${JSON.stringify({ type: 'trace', trace: closing })}\n\n`));
            controller.enqueue(encoder.encode('data: {"type":"sources","sources":[]}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"done"}\n\n'));
            controller.close();
          },
        });
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
      }
      throw new Error(`unexpected fetch to ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    const streamBodies = () =>
      fetchMock.mock.calls
        .filter(([req]) => String(req).endsWith('/api/chat/stream'))
        .map(([, init]) => JSON.parse(init!.body as string));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.click(screen.getByRole('button', { name: /Alle Bereiche/ }));
    fireEvent.click(screen.getByRole('checkbox', { name: /Legal 2026/ }));
    await sendMessage(fetchMock, 'Wie lang ist die Frist, gilt sie in der Probezeit und wer unterschreibt?');

    const followUpButton = await screen.findByRole('button', { name: followUp });
    expect(screen.queryByText(openQuestion, { exact: false })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Weitersuchen' })).toBeNull();
    // The composer's selection is untouched: still one chosen space.
    expect(screen.queryByRole('button', { name: /Alle Bereiche/ })).toBeNull();

    fireEvent.click(followUpButton);
    await waitFor(() => expect(streamBodies()).toHaveLength(2));
    expect(streamBodies()[1]).toMatchObject({ message: followUp, collections: ['legal-2026'] });
    expect(streamBodies()[1]).not.toHaveProperty('continue_search');
  });
});

describe('ChatApp account locale sync', () => {
  beforeEach(() => {
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false,
        media: '',
        onchange: null,
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
    document.documentElement.lang = 'de';
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    document.documentElement.lang = 'de';
  });

  function fetchMockWithMe(meLocale: 'de' | 'en' | null) {
    return vi.fn<(input: RequestInfo | URL) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/collections')) return Promise.resolve(jsonResponse([]));
      if (url.endsWith('/api/conversations')) return Promise.resolve(jsonResponse([]));
      if (url.endsWith('/api/session/me')) return Promise.resolve(jsonResponse({ username: 'ada', locale: meLocale }));
      throw new Error(`unexpected fetch to ${url}`);
    });
  }

  it('applies the account locale over the cookie/browser locale once, on load', async () => {
    vi.stubGlobal('fetch', fetchMockWithMe('en'));

    render(
      <I18nProvider initialLocale="de">
        <ChatApp />
      </I18nProvider>,
    );

    await waitFor(() => expect(document.documentElement.lang).toBe('en'));
  });

  it('leaves the locale untouched and makes no persistence write when the account locale is null', async () => {
    const fetchMock = fetchMockWithMe(null);
    vi.stubGlobal('fetch', fetchMock);

    render(
      <I18nProvider initialLocale="de">
        <ChatApp />
      </I18nProvider>,
    );

    await screen.findByRole('option', { name: 'Bot A' });
    expect(document.documentElement.lang).toBe('de');
    expect(fetchMock.mock.calls.some(([req]) => String(req).endsWith('/api/session/locale'))).toBe(false);
  });
});

describe('ChatApp conversation link', () => {
  beforeEach(() => {
    window.matchMedia = window.matchMedia ?? ((() => ({
      matches: false, media: '', onchange: null, addListener: () => {}, removeListener: () => {},
      addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
    })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, '', '/');
  });

  it('opens the conversation named by ?conversation= and drops the parameter', async () => {
    window.history.replaceState(null, '', '/?conversation=conv-1');
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse(BOTS));
      if (url.endsWith('/api/conversations/conv-1')) {
        return Promise.resolve(jsonResponse({
          id: 'conv-1', bot_id: 'bot-b', title: 'Alt',
          messages: [{ id: 'm1', role: 'user', content: 'Alte Frage aus dem Desktop', sources: [], trace: null }],
        }));
      }
      if (url.endsWith('/api/conversations')) return Promise.resolve(jsonResponse([]));
      return Promise.resolve(jsonResponse([]));
    }));

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    expect(await screen.findByText('Alte Frage aus dem Desktop')).toBeTruthy();
    expect(window.location.search).toBe('');
  });

  it('carries the linked conversation to the login page when the session was revoked', async () => {
    window.history.replaceState(null, '', '/?conversation=conv-1');
    replaceMock.mockClear();
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(
      JSON.stringify({ kind: 'auth_expired', message: 'abgelaufen', detail: null }),
      { status: 401, headers: { 'content-type': 'application/json' } },
    ))));

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    await waitFor(() => expect(replaceMock).toHaveBeenCalledWith('/login?conversation=conv-1'));
  });
});

describe('ChatApp sources panel and bot notices', () => {
  const SOURCE = {
    source: '', original_filename: 'fk-info.pdf', page_start: 2, page_end: 2, document_version: 1,
    document_id: 'doc-1', chunk_id: 1, score: null, collection: 'fk', ref: 3,
  };

  beforeEach(() => {
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false, media: '', onchange: null, addListener: () => {}, removeListener: () => {},
        addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
    window.history.replaceState(null, '', '/?conversation=conv-1');
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.localStorage.clear();
    window.history.replaceState(null, '', '/');
  });

  function stubFetch(bot: Record<string, unknown>) {
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) {
        return Promise.resolve(jsonResponse([{ id: 'bot-a', name: 'Bot A', description: null, retrieval: { enabled: true }, ...bot }]));
      }
      if (url.endsWith('/api/conversations/conv-1')) {
        return Promise.resolve(jsonResponse({
          id: 'conv-1', bot_id: 'bot-a', title: 'Alt',
          messages: [
            { id: 'm1', role: 'user', content: 'Frage', sources: [], trace: null },
            { id: 'm2', role: 'assistant', content: 'Antwort [3]', sources: [SOURCE], trace: null },
          ],
        }));
      }
      return Promise.resolve(jsonResponse([]));
    }));
  }

  it('starts collapsed, opens for the answer via "Quellen anzeigen" and remembers the choice', async () => {
    stubFetch({});
    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    const showForAnswer = await screen.findByRole('button', { name: 'Quellen anzeigen', pressed: false });
    expect(screen.queryByRole('complementary', { name: 'Quellen' })).toBeNull();

    fireEvent.click(showForAnswer);
    const panel = await screen.findByRole('complementary', { name: 'Quellen' });
    expect(panel.textContent).toContain('fk-info.pdf');
    // The cited number, not the position, so it matches "[3]" in the answer.
    expect(panel.querySelector('li span')?.textContent).toBe('3');
    expect(window.localStorage.getItem('weave-chat.sources-panel-open')).toBe('true');

    fireEvent.click(screen.getByRole('button', { name: 'Quellenleiste ausblenden' }));
    expect(screen.queryByRole('complementary', { name: 'Quellen' })).toBeNull();
    expect(window.localStorage.getItem('weave-chat.sources-panel-open')).toBe('false');
  });

  it('hides every source control for a show_sources: false bot and shows its disclaimer', async () => {
    stubFetch({ show_sources: false, disclaimer: 'Testsystem – keine verbindlichen Aussagen' });
    window.localStorage.setItem('weave-chat.sources-panel-open', 'true');
    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    expect((await screen.findByRole('note', { name: 'Hinweis' })).textContent).toBe('Testsystem – keine verbindlichen Aussagen');
    // "[3]" renders as a citation badge after the passage it backs.
    await screen.findByText('Antwort');
    expect(screen.queryByTitle('fk-info.pdf')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Quellen anzeigen' })).toBeNull();
    expect(screen.queryByRole('complementary', { name: 'Quellen' })).toBeNull();
    expect(screen.queryByText('fk-info.pdf')).toBeNull();
  });
});

describe('ChatApp answer feedback', () => {
  beforeEach(() => {
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false, media: '', onchange: null, addListener: () => {}, removeListener: () => {},
        addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, '', '/');
  });

  function feedbackReply(init?: RequestInit): Promise<Response> {
    const body = JSON.parse(init!.body as string);
    return Promise.resolve(jsonResponse({ message_id: 42, rating: body.rating, comment: null, updated_at: '2026-11-17T10:00:00Z' }));
  }

  async function ask(text: string) {
    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: text } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));
  }

  it('offers feedback once the stream done event names the persisted message, and rates that message', async () => {
    let finish: (() => void) | null = null;
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/chat/stream')) {
        const encoder = new TextEncoder();
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort"}\n\n'));
            finish = () => {
              controller.enqueue(encoder.encode('data: {"type":"done","message_id":42}\n\n'));
              controller.close();
            };
          },
        });
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
      }
      if (url.endsWith('/api/messages/42/feedback')) return feedbackReply(init);
      return Promise.resolve(jsonResponse([]));
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    await ask('Frage');

    await screen.findByText('Antwort');
    // Still streaming: no feedback yet.
    expect(screen.queryByRole('button', { name: 'Hilfreich' })).toBeNull();

    await act(async () => finish!());
    fireEvent.click(await screen.findByRole('button', { name: 'Prüfung anfordern' }));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Prüfung anfordern' }).getAttribute('aria-pressed')).toBe('true'));
    const call = fetchMock.mock.calls.find(([req]) => String(req).endsWith('/api/messages/42/feedback'))!;
    expect(call[1]?.method).toBe('PUT');
  });

  it('offers feedback for an answer from the non-streaming fallback, using its message_id', async () => {
    vi.stubGlobal('fetch', vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/chat/stream')) return Promise.reject(new TypeError('fetch failed'));
      if (url.endsWith('/api/chat')) {
        return Promise.resolve(jsonResponse({ conversation_id: 'c-1', message_id: 7, answer: 'Fallback-Antwort', sources: [], trace: null }));
      }
      return Promise.resolve(jsonResponse([]));
    }));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    await ask('Frage');

    await screen.findByText('Fallback-Antwort');
    expect(await screen.findByRole('button', { name: 'Hilfreich', pressed: false })).toBeTruthy();
  });

  it('keeps one conversation when the first turn fails: fallback and retry reuse its id', async () => {
    const chatBodies: Array<Record<string, unknown>> = [];
    const unreachable = (conversationId: string) => new Response(
      JSON.stringify({ kind: 'gateway_unreachable', message: 'nicht erreichbar', detail: null, conversationId }),
      { status: 502, headers: { 'content-type': 'application/json' } },
    );
    vi.stubGlobal('fetch', vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/chat/stream') || url.endsWith('/api/chat')) {
        chatBodies.push(JSON.parse(String(init?.body)));
        return Promise.resolve(unreachable('conv-new'));
      }
      return Promise.resolve(jsonResponse([]));
    }));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    await ask('Frage');
    await waitFor(() => expect(chatBodies).toHaveLength(2));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Nachricht senden' })).toBeTruthy());

    // The stream created the conversation: the fallback continues it.
    expect(chatBodies[0].conversation_id ?? null).toBeNull();
    expect(chatBodies[1].conversation_id).toBe('conv-new');

    // So does the user's retry.
    await ask('Frage');
    await waitFor(() => expect(chatBodies.length).toBeGreaterThanOrEqual(3));
    expect(chatBodies[2].conversation_id).toBe('conv-new');
  });

  it('continues the stored conversation after a rejected first turn (no fallback)', async () => {
    const chatBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/chat/stream')) {
        chatBodies.push(JSON.parse(String(init?.body)));
        return Promise.resolve(new Response(
          JSON.stringify({ kind: 'no_access', message: 'kein Zugriff', detail: null, conversationId: 'conv-403' }),
          { status: 403, headers: { 'content-type': 'application/json' } },
        ));
      }
      return Promise.resolve(jsonResponse([]));
    }));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    await ask('Frage');
    await waitFor(() => expect(chatBodies).toHaveLength(1));
    await ask('Frage');
    await waitFor(() => expect(chatBodies).toHaveLength(2));
    expect(chatBodies[1].conversation_id).toBe('conv-403');
  });

  it('continues the conversation a failed fallback names when the stream never reached the server', async () => {
    const chatBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal('fetch', vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/chat/stream')) return Promise.reject(new TypeError('fetch failed'));
      if (url.endsWith('/api/chat')) {
        chatBodies.push(JSON.parse(String(init?.body)));
        return Promise.resolve(new Response(
          JSON.stringify({ kind: 'gateway_unreachable', message: 'nicht erreichbar', detail: null, conversationId: 'conv-fb' }),
          { status: 502, headers: { 'content-type': 'application/json' } },
        ));
      }
      return Promise.resolve(jsonResponse([]));
    }));

    render(<ChatApp />);
    await screen.findByRole('option', { name: 'Bot A' });
    await ask('Frage');
    await waitFor(() => expect(chatBodies).toHaveLength(1));
    await ask('Frage');
    await waitFor(() => expect(chatBodies).toHaveLength(2));
    expect(chatBodies[0].conversation_id ?? null).toBeNull();
    expect(chatBodies[1].conversation_id).toBe('conv-fb');
  });

  it('replays the stored rating of a reopened conversation', async () => {
    window.history.replaceState(null, '', '/?conversation=conv-1');
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/conversations/conv-1')) {
        return Promise.resolve(jsonResponse({
          id: 'conv-1', bot_id: 'bot-a', title: 'Alt',
          messages: [
            { id: 41, role: 'user', content: 'Frage', sources: null, trace: null, created_at: 'x', feedback: null },
            { id: 42, role: 'assistant', content: 'Alte Antwort', sources: null, trace: null, created_at: 'x',
              feedback: { rating: 'wrong', comment: null, updated_at: 'x' } },
          ],
        }));
      }
      return Promise.resolve(jsonResponse([]));
    }));

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    await screen.findByText('Alte Antwort');
    expect(screen.getByRole('button', { name: 'Falsch' }).getAttribute('aria-pressed')).toBe('true');
    // One feedback row: the user message never gets one.
    expect(screen.getAllByRole('group', { name: 'Wie hilfreich war diese Antwort?' })).toHaveLength(1);
  });
});

describe('ChatApp switching conversations', () => {
  const CONVERSATIONS = [
    { id: 'conv-a', bot_id: 'bot-a', title: 'Gespräch A', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
    { id: 'conv-b', bot_id: 'bot-a', title: 'Gespräch B', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
  ];
  const stored = (id: string, text: string) => jsonResponse({
    id, bot_id: 'bot-a', title: id,
    messages: [{ id: `${id}-m1`, role: 'user', content: text, sources: null, trace: null, created_at: 'x', feedback: null }],
  });
  const unreachable = () => new Response(
    JSON.stringify({ kind: 'gateway_unreachable', message: 'nicht erreichbar', detail: null }),
    { status: 502, headers: { 'content-type': 'application/json' } },
  );

  function stubApi(handle: (url: string, init?: RequestInit) => Promise<Response> | null) {
    vi.stubGlobal('fetch', vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>((input, init) => {
      const url = String(input);
      const handled = handle(url, init);
      if (handled) return handled;
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/conversations')) return Promise.resolve(jsonResponse(CONVERSATIONS));
      return Promise.resolve(jsonResponse([]));
    }));
  }

  beforeEach(() => {
    window.matchMedia = window.matchMedia ?? ((() => ({
      matches: false, media: '', onchange: null, addListener: () => {}, removeListener: () => {},
      addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
    })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('ends the running answer and names the reason when the other conversation cannot be opened', async () => {
    stubApi((url, init) => {
      if (url.endsWith('/api/conversations/conv-b')) return Promise.resolve(unreachable());
      if (!url.endsWith('/api/chat/stream')) return null;
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('data: {"type":"delta","text":"Halbe Antwort"}\n\n'));
          init?.signal?.addEventListener('abort', () => controller.error(new DOMException('aborted', 'AbortError')));
        },
      });
      return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
    });

    render(<ChatApp />);
    const idleTitle = document.title;
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.change(await screen.findByPlaceholderText('Nachricht schreiben…'), { target: { value: 'Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));
    await screen.findByText('Halbe Antwort');
    expect(document.title).not.toBe(idleTitle);

    fireEvent.click(screen.getByRole('button', { name: 'Gespräch B' }));

    expect(await screen.findByText(/Verbindung wurde während der Antwort unterbrochen/)).toBeTruthy();
    expect(document.title).toBe(idleTitle);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(screen.getByText(/Weave-API ist gerade nicht erreichbar/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Gespräch B' })).toBeTruthy();
  });

  const answering = (init?: RequestInit) => Promise.resolve(new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"type":"delta","text":"Halbe Antwort"}\n\n'));
      init?.signal?.addEventListener('abort', () => controller.error(new DOMException('aborted', 'AbortError')));
    },
  }), { status: 200, headers: { 'content-type': 'text/event-stream', 'x-conversation-id': 'conv-neu' } }));

  async function ask(question: string) {
    await screen.findByRole('option', { name: 'Bot A' });
    fireEvent.change(await screen.findByPlaceholderText('Nachricht schreiben…'), { target: { value: question } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));
    await screen.findByText('Halbe Antwort');
  }

  it('ends an answer started before a linked conversation turns out to be missing', async () => {
    window.history.replaceState(null, '', '/?conversation=conv-weg');
    let finishHistory: () => void = () => {};
    stubApi((url, init) => {
      if (url.endsWith('/api/chat/stream')) return answering(init);
      if (url.endsWith('/api/conversations/conv-weg')) return Promise.resolve(new Response('{}', { status: 404 }));
      if (url.endsWith('/api/conversations')) {
        return new Promise((resolve) => { finishHistory = () => resolve(jsonResponse(CONVERSATIONS)); });
      }
      return null;
    });

    render(<ChatApp />);
    const idleTitle = document.title;
    await ask('Frage');
    expect(document.title).not.toBe(idleTitle);
    await act(async () => finishHistory());

    expect(await screen.findByText(/Verbindung wurde während der Antwort unterbrochen/)).toBeTruthy();
    expect(screen.getByText('Halbe Antwort')).toBeTruthy();
    expect(document.title).toBe(idleTitle);
  });

  it.each([['the start view', false], ['an old conversation', true]])(
    'keeps a new conversation started from %s while the history is being deleted',
    async (_from, opened) => {
      vi.spyOn(window, 'confirm').mockReturnValue(true);
      let finishDelete: () => void = () => {};
      let signal: AbortSignal | null | undefined;
      stubApi((url, init) => {
        if (init?.method === 'DELETE') {
          return new Promise((resolve) => { finishDelete = () => resolve(new Response(null, { status: 204 })); });
        }
        if (url.endsWith('/api/conversations/conv-a')) return Promise.resolve(stored('conv-a', 'Text A'));
        if (!url.endsWith('/api/chat/stream')) return null;
        signal = init?.signal;
        return answering(init);
      });

      render(<ChatApp />);
      const old = await screen.findByRole('button', { name: 'Gespräch A' });
      if (opened) {
        fireEvent.click(old);
        await screen.findByText('Text A');
      }
      fireEvent.click(screen.getByRole('button', { name: 'Verlauf löschen' }));
      if (opened) fireEvent.click(screen.getByRole('button', { name: 'Neues Gespräch' }));
      await ask('Neue Frage');
      await act(async () => finishDelete());

      expect(screen.getByText('Neue Frage')).toBeTruthy();
      expect(screen.getByText('Halbe Antwort')).toBeTruthy();
      expect(signal?.aborted).toBe(false);
    },
  );

  it('clears the open conversation with the history even after another question in it', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    let finishDelete: () => void = () => {};
    stubApi((url, init) => {
      if (init?.method === 'DELETE') {
        return new Promise((resolve) => { finishDelete = () => resolve(new Response(null, { status: 204 })); });
      }
      if (url.endsWith('/api/conversations/conv-a')) return Promise.resolve(stored('conv-a', 'Text A'));
      return url.endsWith('/api/chat/stream') ? Promise.resolve(new Response('data: {"type":"delta","text":"Halbe Antwort"}\n\n', {
        status: 200, headers: { 'content-type': 'text/event-stream', 'x-conversation-id': 'conv-a' },
      })) : null;
    });

    render(<ChatApp />);
    fireEvent.click(await screen.findByRole('button', { name: 'Gespräch A' }));
    await screen.findByText('Text A');
    fireEvent.click(screen.getByRole('button', { name: 'Verlauf löschen' }));
    await ask('Nachfrage');
    await act(async () => finishDelete());

    expect(screen.queryByText('Text A')).toBeNull();
    expect(screen.queryByText('Nachfrage')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Gespräch A' })).toBeNull();
  });

  it.each([['loaded', true], ['still loading', false]])(
    'keeps a conversation that is %s when the delete of the previous one finishes',
    async (_state, loadedFirst) => {
      vi.spyOn(window, 'confirm').mockReturnValue(true);
      let finishDelete: () => void = () => {};
      let finishLoad: () => void = () => {};
      stubApi((url, init) => {
        if (init?.method === 'DELETE') {
          return new Promise((resolve) => { finishDelete = () => resolve(new Response(null, { status: 204 })); });
        }
        if (url.endsWith('/api/conversations/conv-a')) return Promise.resolve(stored('conv-a', 'Text A'));
        if (url.endsWith('/api/conversations/conv-b')) {
          return new Promise((resolve) => { finishLoad = () => resolve(stored('conv-b', 'Text B')); });
        }
        return null;
      });

      render(<ChatApp />);
      fireEvent.click(await screen.findByRole('button', { name: 'Gespräch A' }));
      await screen.findByText('Text A');
      fireEvent.click(screen.getAllByRole('button', { name: 'Konversation löschen' })[0]);
      fireEvent.click(screen.getByRole('button', { name: 'Gespräch B' }));

      const steps = loadedFirst ? [() => finishLoad(), () => finishDelete()] : [() => finishDelete(), () => finishLoad()];
      for (const step of steps) await act(async () => step());

      await waitFor(() => expect(screen.queryByRole('button', { name: 'Gespräch A' })).toBeNull());
      expect(screen.getByText('Text B')).toBeTruthy();
    },
  );
});

describe('ChatApp no-access screen', () => {
  beforeEach(() => {
    window.matchMedia =
      window.matchMedia ??
      ((() => ({
        matches: false, media: '', onchange: null, addListener: () => {}, removeListener: () => {},
        addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
      })) as unknown as typeof window.matchMedia);
    Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  // Weave-API's 403 for a caller without any knowledge-space grant -- also
  // what a lagging permission sync used to produce -- as this app's own
  // Route Handlers forward it: already shaped as a `no_access` MappedError
  // (lib/errors.ts, lib/api-client.ts's toJsonResult).
  function noAccessResponse(): Response {
    return new Response(JSON.stringify({ kind: 'no_access', message: 'Kein Zugriff', detail: 'No knowledge space access' }), {
      status: 403,
      headers: { 'content-type': 'application/json' },
    });
  }

  it('recovers from a no-access answer at mount via "Erneut prüfen"', async () => {
    let granted = false;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(granted ? jsonResponse([BOTS[0]]) : noAccessResponse());
      return Promise.resolve(jsonResponse([]));
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);

    expect(await screen.findByRole('heading', { name: 'Kein Zugriff auf Wissensbereiche' })).toBeTruthy();

    // Still no grant: the screen stays.
    fireEvent.click(screen.getByRole('button', { name: 'Erneut prüfen' }));
    await waitFor(() => {
      expect(fetchMock.mock.calls.filter(([req]) => String(req).endsWith('/api/bots'))).toHaveLength(2);
    });
    expect(await screen.findByRole('button', { name: 'Erneut prüfen' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Kein Zugriff auf Wissensbereiche' })).toBeTruthy();

    // The grant has arrived: the retry brings up the chat.
    granted = true;
    await waitFor(() => {
      expect((screen.getByRole('button', { name: 'Erneut prüfen' }) as HTMLButtonElement).disabled).toBe(false);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Erneut prüfen' }));
    expect(await screen.findByRole('option', { name: 'Bot A' })).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'Kein Zugriff auf Wissensbereiche' })).toBeNull();
  });

  it('re-checks once when the tab regains focus instead of polling', async () => {
    let granted = false;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(granted ? jsonResponse([BOTS[0]]) : noAccessResponse());
      return Promise.resolve(jsonResponse([]));
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);
    await screen.findByRole('heading', { name: 'Kein Zugriff auf Wissensbereiche' });

    granted = true;
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(await screen.findByRole('option', { name: 'Bot A' })).toBeTruthy();
  });

  it('keeps a working chat when the post-turn conversations refresh answers no-access', async () => {
    let conversationsCalls = 0;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/bots')) return Promise.resolve(jsonResponse([BOTS[0]]));
      if (url.endsWith('/api/conversations')) {
        conversationsCalls += 1;
        return Promise.resolve(conversationsCalls === 1 ? jsonResponse([]) : noAccessResponse());
      }
      if (url.endsWith('/api/chat/stream')) {
        const encoder = new TextEncoder();
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode('data: {"type":"delta","text":"Antwort"}\n\n'));
            controller.enqueue(encoder.encode('data: {"type":"done","message_id":42}\n\n'));
            controller.close();
          },
        });
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }));
      }
      return Promise.resolve(jsonResponse([]));
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<I18nProvider initialLocale="de"><ChatApp /></I18nProvider>);
    const textarea = (await screen.findByPlaceholderText('Nachricht schreiben…')) as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'Frage' } });
    fireEvent.click(screen.getByRole('button', { name: 'Nachricht senden' }));

    await screen.findByText('Antwort');
    await waitFor(() => expect(conversationsCalls).toBe(2));
    expect(screen.queryByRole('heading', { name: 'Kein Zugriff auf Wissensbereiche' })).toBeNull();
    expect(screen.getByText('Antwort')).toBeTruthy();
    expect(screen.getByPlaceholderText('Nachricht schreiben…')).toBeTruthy();
  });
});
