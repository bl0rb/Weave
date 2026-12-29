'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { Info, Menu, PanelRight } from 'lucide-react';
import { Rail } from '@/components/chat/rail';
import { MessageList } from '@/components/chat/message-list';
import { Composer } from '@/components/chat/composer';
import { SourcesPanel } from '@/components/chat/sources-panel';
import { CitationHighlightProvider } from '@/components/chat/citations';
import { PassageDialogProvider } from '@/components/chat/passage-dialog';
import { ErrorBanner } from '@/components/chat/error-banner';
import { NoAccess } from '@/components/chat/no-access';
import { Button } from '@/components/ui/button';
import { useI18n } from '@/i18n/provider';
import { deleteJson, getJson, postJson } from '@/lib/api-client';
import { errorForInterruptedStream, errorForNetworkFailure, errorForStreamEvent, mappedError, type MappedError } from '@/lib/errors';
import { consumeChatStream } from '@/lib/run-chat-stream';
import { CONVERSATION_PARAM, safeConversationId } from '@/lib/conversation-link';
import { useBusyTabIndicator } from '@/lib/busy-tab';
import {
  applyAgentStatus,
  buildChatRequestBody,
  pendingAssistantMessage,
  scopeLabel,
  uiMessageFromStored,
  userMessage,
  type UiMessage,
} from '@/lib/chat-types';
import type { Bot, ChatRequestBody, ChatResponseBody, Collection, ConversationSummary, MeResponse, StoredConversation } from '@/types/weave-api';

// Per-browser memory of whether the sources panel is expanded (it starts
// collapsed). Storage can be unavailable (private mode, blocked site data):
// then the panel simply starts collapsed every time.
const SOURCES_PANEL_STORAGE_KEY = 'weave-chat.sources-panel-open';

function readSourcesPanelOpen(): boolean {
  try {
    return window.localStorage.getItem(SOURCES_PANEL_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

function writeSourcesPanelOpen(open: boolean) {
  try {
    window.localStorage.setItem(SOURCES_PANEL_STORAGE_KEY, String(open));
  } catch {
    // Not remembered — harmless.
  }
}

export function ChatApp() {
  const router = useRouter();
  const { t, locale, applyLocale } = useI18n();

  const [bots, setBots] = useState<Bot[] | null>(null);
  const [botsError, setBotsError] = useState<MappedError | null>(null);
  // Weave-API's 403 for a non-admin without any knowledge-space grant. Set
  // only by the initial load's /api/bots (loadInitial below), never by a
  // later request, and cleared again by <NoAccess/>'s retry: a short gap in
  // the permission sync must not turn a working chat into a dead end.
  const [noAccess, setNoAccess] = useState(false);
  const [collections, setCollections] = useState<Collection[] | null>(null);
  const [collectionsError, setCollectionsError] = useState<MappedError | null>(null);
  // The composer's knowledge-space (scope-picker) selection — a real
  // per-request FILTER (see ChatRequestBody.collections's own docstring in
  // types/weave-api.ts) — empty means "no filter", not "filter to
  // nothing". Deliberately NOT reset on bot switch / new conversation: it
  // represents what the user wants to search, independent of which bot or
  // conversation that happens in — a slug the next bot's own scope has no
  // use for is silently dropped server-side, exactly like any other
  // out-of-scope filter entry (contracts/internal-chat.md).
  const [selectedCollections, setSelectedCollections] = useState<string[]>([]);

  const [selectedBotId, setSelectedBotId] = useState<string | null>(null);
  const [selectedEndpointId, setSelectedEndpointId] = useState<string | null>(null);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const conversationIdRef = useRef(conversationId);
  useEffect(() => {
    conversationIdRef.current = conversationId;
  }, [conversationId]);
  const [messages, setMessages] = useState<UiMessage[]>([]);
  // Title prefix + weaving favicon while an answer streams (lib/busy-tab.ts).
  useBusyTabIndicator(messages.some((m) => m.streaming));
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);

  const [conversations, setConversations] = useState<ConversationSummary[] | null>(null);
  const [conversationsError, setConversationsError] = useState<MappedError | null>(null);
  const [conversationActionError, setConversationActionError] = useState<MappedError | null>(null);

  // Which assistant message's sources the right-hand SourcesPanel shows —
  // `null` means "the latest one" (see `activeSourceMessage` below), the
  // default per design target 2. Reset to `null` on every new turn/
  // conversation switch so the panel keeps following the newest answer
  // unless the caller explicitly pins an older one.
  const [selectedSourceMessageId, setSelectedSourceMessageId] = useState<string | null>(null);
  // Collapsed by default; read from storage after mount (not during render)
  // so the server-rendered markup and the first client render agree.
  const [sourcesPanelOpen, setSourcesPanelOpenState] = useState(false);
  useEffect(() => setSourcesPanelOpenState(readSourcesPanelOpen()), []);
  function setSourcesPanelOpen(open: boolean) {
    setSourcesPanelOpenState(open);
    writeSourcesPanelOpen(open);
  }
  // GET /v1/me's `api_tokens_enabled` — gates the rail's "API-Zugang".
  const [apiTokensEnabled, setApiTokensEnabled] = useState(false);

  // The rail's own off-canvas drawer state below the 900px breakpoint (see
  // globals.css's `.chat-rail`) — irrelevant, and always effectively
  // "open", above it. `railToggleRef` gets focus back once the drawer
  // closes, so keyboard/screen-reader users land back on the control that
  // opened it instead of losing their place.
  const [railOpen, setRailOpen] = useState(false);
  const railToggleRef = useRef<HTMLButtonElement>(null);

  function closeRail() {
    setRailOpen(false);
    railToggleRef.current?.focus();
  }

  // Guards against setting state from a turn the user has since abandoned
  // (switched bot / started a new one) while its request was in flight.
  const activeTurnRef = useRef<string | null>(null);
  // Cancels the in-flight turn's stream request once it is abandoned or the
  // component unmounts, so the generation does not keep running unseen.
  const turnAbortRef = useRef<AbortController | null>(null);
  // Bumped by everything that changes what the conversation view shows
  // (abandoning a turn, starting a turn); a conversation load only applies
  // its response if no such change happened while it was in flight.
  const viewSeqRef = useRef(0);

  function abandonActiveTurn() {
    activeTurnRef.current = null;
    turnAbortRef.current?.abort();
    turnAbortRef.current = null;
    viewSeqRef.current += 1;
  }

  useEffect(() => () => turnAbortRef.current?.abort(), []);

  // Re-fetches the rail's history list — called on mount and again after
  // anything that can change it (a turn creating/renaming a conversation,
  // or a delete) so the rail never goes stale. A `no_access` here only shows
  // as the rail's error: it must not replace a working chat with <NoAccess/>
  // (that latch belongs to loadInitial's /api/bots alone).
  const refreshConversations = useCallback(async () => {
    const result = await getJson<ConversationSummary[]>('/api/conversations');
    if (result.ok) {
      setConversations(result.data);
      setConversationsError(null);
    } else {
      setConversationsError(result.error);
      if (result.error.kind === 'auth_expired') router.replace('/login');
    }
  }, [router]);

  // Everything the chat loads up front: bots, spaces, the account (/me),
  // then the rail's history. Runs once at mount and again from <NoAccess/>'s
  // retry (retryAccess below) -- on the retry it is still the first load that
  // gets past the access gate, so the account locale and `?conversation=`
  // are applied then, exactly once.
  async function loadInitial(isCancelled: () => boolean = () => false) {
    const [botsResult, collectionsResult, meResult] = await Promise.all([
      getJson<Bot[]>('/api/bots'),
      getJson<Collection[]>('/api/collections'),
      getJson<MeResponse>('/api/session/me'),
    ]);
    if (isCancelled()) return;

    if (botsResult.ok) {
      setBots(botsResult.data);
      setBotsError(null);
      setNoAccess(false);
      setSelectedBotId((current) => current ?? botsResult.data[0]?.id ?? null);
    } else {
      setBotsError(botsResult.error);
      if (botsResult.error.kind === 'auth_expired') {
        const linked = safeConversationId(new URLSearchParams(window.location.search).get(CONVERSATION_PARAM));
        router.replace(linked ? `/login?${CONVERSATION_PARAM}=${linked}` : '/login');
        return;
      }
      if (botsResult.error.kind === 'no_access') {
        setNoAccess(true);
        return;
      }
      // Any other failure (e.g. a 503 while the permission mirror is stale)
      // is a retryable banner in the chat, not the no-access dead end.
      setNoAccess(false);
    }

    if (collectionsResult.ok) {
      setCollections(collectionsResult.data);
      setCollectionsError(null);
    } else {
      setCollectionsError(collectionsResult.error);
    }

    // Account locale wins over whatever the cookie/browser picked, but
    // only once, on the first load past the access gate — `locale`/
    // `applyLocale` are read from this render only (see the eslint-disable
    // on the mount effect below); this must never become a dependency of
    // that effect, or every manual switch via <LanguageSwitch/> would re-run
    // it and immediately re-apply the (by-then stale) account value.
    if (meResult.ok && meResult.data.locale && meResult.data.locale !== locale) {
      applyLocale(meResult.data.locale);
    }
    if (meResult.ok) setApiTokensEnabled(meResult.data.api_tokens_enabled === true);

    await refreshConversations();

    // `?conversation=<id>` -- the desktop app's "Im Web öffnen" link --
    // opens that conversation once, then leaves a plain URL behind.
    const linked = new URLSearchParams(window.location.search).get('conversation');
    if (linked && !isCancelled()) {
      window.history.replaceState(null, '', window.location.pathname);
      await handleSelectConversation(linked);
    }
  }

  useEffect(() => {
    let cancelled = false;
    void loadInitial(() => cancelled);
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once on mount only
  }, []);

  // <NoAccess/>'s "Erneut prüfen": re-runs the whole initial load; it clears
  // the screen only once /api/bots no longer answers `no_access` (so the
  // screen does not flash away while the check runs). One check at a time.
  const retryingAccessRef = useRef(false);
  async function retryAccess() {
    if (retryingAccessRef.current) return;
    retryingAccessRef.current = true;
    try {
      await loadInitial();
    } finally {
      retryingAccessRef.current = false;
    }
  }

  // While the no-access screen shows, re-check once whenever the user comes
  // back to the tab (focus / visibilitychange) -- e.g. after asking an admin
  // for a grant -- instead of polling in the background.
  useEffect(() => {
    if (!noAccess) return;
    function recheck() {
      if (document.visibilityState === 'visible') void retryAccess();
    }
    window.addEventListener('focus', recheck);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      document.removeEventListener('visibilitychange', recheck);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- re-subscribed only when the screen toggles
  }, [noAccess]);

  function updateMessage(id: string, updater: (message: UiMessage) => UiMessage) {
    setMessages((prev) => prev.map((message) => (message.id === id ? updater(message) : message)));
  }

  // Both handlers below abandon whatever turn is currently in flight
  // (activeTurnRef.current = null makes every one of runTurn/runFallback's
  // `if (activeTurnRef.current !== turnId) return;` guards fire the next
  // time that turn's promise chain resumes, so it can no longer touch
  // `messages` for the conversation the user has since left). `sending`
  // must be reset in the SAME place: it is only ever cleared by
  // handleSend's own `finally` block, which is itself guarded by that same
  // `activeTurnRef.current === turnId` check — so once a turn is
  // abandoned here, that `finally` will see the check fail and skip
  // `setSending(false)` forever, leaving the Composer permanently
  // disabled. Deliberately NOT disabling these actions while `sending` is
  // true instead (the alternative fix): abandoning an in-flight turn is
  // the user's only way out of a slow or hung request short of reloading
  // the page, so both must stay clickable during one — that is exactly
  // the case this reset makes safe.
  function handleSelectBot(botId: string) {
    if (botId === selectedBotId) return;
    abandonActiveTurn();
    setSending(false);
    setSelectedBotId(botId);
    setSelectedEndpointId(null);
    setConversationId(null);
    setMessages([]);
    setSelectedSourceMessageId(null);
  }

  function handleNewConversation() {
    abandonActiveTurn();
    setSending(false);
    setConversationId(null);
    setMessages([]);
    setSelectedSourceMessageId(null);
    closeRail();
  }

  function handleToggleCollection(slug: string) {
    setSelectedCollections((prev) => (prev.includes(slug) ? prev.filter((s) => s !== slug) : [...prev, slug]));
  }

  function handleClearCollections() {
    setSelectedCollections([]);
  }

  const runFallback = useCallback(
    async (turnId: string, assistantId: string, body: ChatRequestBody) => {
      const result = await postJson<ChatResponseBody>('/api/chat', body);
      if (activeTurnRef.current !== turnId) return;

      if (!result.ok) {
        if (result.error.kind === 'auth_expired') {
          router.replace('/login');
          return;
        }
        // The turn is stored in this conversation: a retry continues it.
        if (result.error.conversationId) setConversationId(result.error.conversationId);
        updateMessage(assistantId, (m) => ({ ...m, streaming: false, error: result.error }));
        return;
      }

      setConversationId(result.data.conversation_id);
      updateMessage(assistantId, (m) => ({
        ...m,
        streaming: false,
        content: result.data.answer,
        sources: result.data.sources ?? [],
        trace: result.data.trace,
        viaFallback: true,
        ...(typeof result.data.message_id === 'number' ? { serverId: result.data.message_id } : {}),
      }));
    },
    [router]
  );

  const runTurn = useCallback(
    async (turnId: string, assistantId: string, body: ChatRequestBody, signal: AbortSignal) => {
      let response: Response;
      try {
        response = await fetch('/api/chat/stream', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
          signal,
        });
      } catch {
        // Aborted on purpose (turn abandoned or unmounted): nothing to show.
        if (activeTurnRef.current !== turnId || signal.aborted) return;
        // Could not even reach our own server — try the non-streaming
        // fallback once before giving up on this turn.
        await runFallback(turnId, assistantId, body);
        return;
      }

      if (activeTurnRef.current !== turnId) return;

      if (!response.ok) {
        const parsed = (await response.json().catch(() => null)) as MappedError | null;
        const error = parsed ?? mappedError('unknown', null);

        if (error.kind === 'auth_expired') {
          router.replace('/login');
          return;
        }
        // Weave-API stored the turn (in a new conversation for a first
        // turn) before Weave-Runtime failed: the fallback and a retry
        // continue that conversation, so its unanswered question is reused
        // instead of a new conversation being started each time.
        const failedConversationId = error.conversationId ?? null;
        if (failedConversationId) setConversationId(failedConversationId);
        if (error.kind === 'gateway_unreachable') {
          await runFallback(
            turnId, assistantId, failedConversationId ? { ...body, conversation_id: failedConversationId } : body,
          );
          return;
        }
        if (error.kind === 'conversation_not_found') {
          // The id this turn was continuing no longer resolves — drop it
          // so a retry starts a fresh conversation instead of repeating
          // the same failure.
          setConversationId(null);
        }
        updateMessage(assistantId, (m) => ({ ...m, streaming: false, error }));
        return;
      }

      const newConversationId = response.headers.get('x-conversation-id');
      if (newConversationId) setConversationId(newConversationId);

      if (!response.body) {
        updateMessage(assistantId, (m) => ({ ...m, streaming: false, error: mappedError('unknown', null) }));
        return;
      }

      // Long n8n agent runs can now legitimately go minutes between
      // deltas (kept alive underneath by the transport's own keepalive
      // comments — see sse.ts), which would otherwise leave the
      // "Antwort wird erzeugt…" placeholder looking stuck. Re-armed on
      // every delta; fires once after 30s of silence to swap the
      // placeholder copy. Cleared in the `finally` below so it never fires
      // after the turn has already ended, including when consumeChatStream
      // itself throws (e.g. a genuine transport error from reader.read()).
      let slowTimer: ReturnType<typeof setTimeout> | null = null;
      const armSlowTimer = () => {
        if (slowTimer) clearTimeout(slowTimer);
        slowTimer = setTimeout(() => {
          if (activeTurnRef.current === turnId) updateMessage(assistantId, (m) => ({ ...m, slowResponse: true }));
        }, 30_000);
      };
      armSlowTimer();

      let outcome: Awaited<ReturnType<typeof consumeChatStream>>;
      try {
        outcome = await consumeChatStream(response.body, {
          onTrace: (trace) => {
            if (activeTurnRef.current === turnId) updateMessage(assistantId, (m) => ({ ...m, trace }));
          },
          onDelta: (text) => {
            armSlowTimer();
            if (activeTurnRef.current === turnId) {
              updateMessage(assistantId, (m) => ({
                ...m, content: m.content + text, slowResponse: false, progressLine: null,
              }));
            }
          },
          onSources: (sources) => {
            if (activeTurnRef.current === turnId) updateMessage(assistantId, (m) => ({ ...m, sources }));
          },
          onDone: (messageId) => {
            // The answer is final -- show it as such and free the input
            // while the stream still waits for the conversation title.
            // Its persisted id enables the feedback row (answer-feedback.tsx).
            if (slowTimer) clearTimeout(slowTimer);
            if (activeTurnRef.current === turnId) {
              updateMessage(assistantId, (m) => ({ ...m, streaming: false, ...(messageId !== undefined ? { serverId: messageId } : {}) }));
              setSending(false);
            }
          },
          onStatus: (event) => {
            // Agent-mode research (planning/researching/merging) can take a
            // while with no `delta` yet -- re-arming here keeps the >30s
            // "arbeitet noch" hint keyed off genuine silence, not off an
            // agent turn that is actively reporting progress.
            armSlowTimer();
            if (activeTurnRef.current === turnId) {
              updateMessage(assistantId, (m) => ({
                ...m, progressLine: event.message, agentStatuses: applyAgentStatus(m.agentStatuses, event),
              }));
            }
          },
        });
      } finally {
        if (slowTimer) clearTimeout(slowTimer);
      }

      if (activeTurnRef.current !== turnId || signal.aborted) return;

      if (outcome.status === 'done') {
        updateMessage(assistantId, (m) => ({ ...m, streaming: false }));
      } else if (outcome.status === 'error') {
        updateMessage(assistantId, (m) => ({ ...m, streaming: false, error: errorForStreamEvent(outcome.detail) }));
      } else {
        updateMessage(assistantId, (m) => ({ ...m, streaming: false, error: errorForInterruptedStream() }));
      }
    },
    [router, runFallback]
  );

  // Pulled out of handleSend so handleResetScopeAndRetry (the guard
  // banner's "Auswahl zurücksetzen & neu fragen" action) can resend the
  // last question against an EXPLICIT empty collections filter without
  // racing `setSelectedCollections`'s own async state update — React
  // batches that setState, so reading `selectedCollections` again in the
  // same tick would still see the OLD selection, not the just-cleared one.
  // The LLM endpoints the selected bot offers (own first). A choice the
  // current bot does not offer falls back to its first entry, so what the
  // picker shows is always what is sent.
  const botEndpoints = bots?.find((bot) => bot.id === selectedBotId)?.llm_endpoints ?? [];
  const effectiveEndpointId = botEndpoints.some((endpoint) => endpoint.id === selectedEndpointId)
    ? selectedEndpointId
    : (botEndpoints[0]?.id ?? null);

  const sendTurn = useCallback(
    async (text: string, collectionsForRequest: string[]) => {
      const trimmed = text.trim();
      if (!trimmed || !selectedBotId || sending) return;

      const userMsg = userMessage(trimmed);
      const assistantMsg = pendingAssistantMessage();
      const turnId = assistantMsg.id;
      activeTurnRef.current = turnId;
      const controller = new AbortController();
      turnAbortRef.current = controller;
      viewSeqRef.current += 1;

      setMessages((prev) => [...prev, userMsg, assistantMsg]);
      setSelectedSourceMessageId(null);
      setConversationActionError(null);
      setSending(true);

      const body = buildChatRequestBody({
        botId: selectedBotId,
        message: trimmed,
        conversationId,
        selectedCollections: collectionsForRequest,
        llmEndpoint: effectiveEndpointId,
      });

      try {
        await runTurn(turnId, assistantMsg.id, body, controller.signal);
      } catch (cause) {
        // An abort (turn abandoned or unmounted) ends the stream read with
        // an AbortError — that is not a failure of the turn.
        if (activeTurnRef.current === turnId && !controller.signal.aborted) {
          updateMessage(assistantMsg.id, (m) => ({ ...m, streaming: false, error: errorForNetworkFailure(cause) }));
        }
      } finally {
        if (activeTurnRef.current === turnId) setSending(false);
        // The turn above may have created a brand-new conversation or
        // changed an existing one's title/updated_at — refresh regardless
        // of whether this turn was since abandoned, so the rail's history
        // never shows a stale list.
        void refreshConversations();
      }
    },
    [selectedBotId, effectiveEndpointId, conversationId, sending, runTurn, refreshConversations]
  );

  async function handleSend() {
    const trimmed = draft.trim();
    // Same guard as sendTurn, checked BEFORE clearing the draft so a send
    // that would be rejected never throws the typed question away.
    if (!trimmed || !selectedBotId || sending) return;
    setDraft('');
    await sendTurn(trimmed, selectedCollections);
  }

  // The guard banner's own one-click fix for `reason: 'filter_excluded_all'`
  // (see guard-banner.tsx): the caller's own knowledge-space selection is
  // what excluded every collection this bot could otherwise search, so
  // clearing it and resending the same question is guaranteed to be a
  // meaningfully different retry, not just a repeat of the same failure.
  // Resends the question the clicked banner's answer responded to (the
  // nearest preceding user message), not whatever was asked last.
  function handleResetScopeAndRetry(assistantMessageId: string) {
    const index = messages.findIndex((message) => message.id === assistantMessageId);
    const question = messages.slice(0, Math.max(index, 0)).findLast((message) => message.role === 'user')?.content;
    if (!question) return;
    setSelectedCollections([]);
    void sendTurn(question, []);
  }

  // Loads one past conversation's full transcript (GET
  // /api/conversations/{id}) back into view — same abandon-safety pattern
  // as handleSelectBot/handleNewConversation above: any turn still in
  // flight for whatever was open before is abandoned first.
  async function handleSelectConversation(id: string) {
    closeRail();
    if (id === conversationId) return;
    abandonActiveTurn();
    setSending(false);
    setConversationActionError(null);
    const seq = viewSeqRef.current;

    const result = await getJson<StoredConversation>(`/api/conversations/${encodeURIComponent(id)}`);
    if (!result.ok || seq !== viewSeqRef.current) {
      const activeAnswerId = activeTurnRef.current;
      setMessages((prev) => prev.map((m) => (
        m.streaming && m.id !== activeAnswerId ? { ...m, streaming: false, error: errorForInterruptedStream() } : m
      )));
    }
    // A newer selection, new conversation, bot switch or turn happened
    // while this load was in flight — its result is stale.
    if (seq !== viewSeqRef.current) return;
    if (!result.ok) {
      if (result.error.kind === 'auth_expired') {
        router.replace('/login');
        return;
      }
      setConversationActionError(result.error);
      return;
    }

    setConversationsError(null);
    setSelectedBotId(result.data.bot_id);
    setConversationId(result.data.id);
    setMessages(result.data.messages.map(uiMessageFromStored));
    setSelectedSourceMessageId(null);
  }

  // Permanently removes one past conversation (DELETE
  // /api/conversations/{id}). A destructive, irreversible action — same
  // window.confirm discipline as this codebase's other delete actions
  // (e.g. Weave-Ingest's import-sync.tsx / imports/[id]/page.tsx).
  async function handleDeleteConversation(id: string) {
    if (!window.confirm(t('chat.confirm.deleteConversation'))) return;

    const result = await deleteJson(`/api/conversations/${id}`);
    if (!result.ok) {
      if (result.error.kind === 'auth_expired') {
        router.replace('/login');
        return;
      }
      setConversationActionError(result.error);
      return;
    }

    setConversationsError(null);
    setConversationActionError(null);
    setConversations((prev) => prev?.filter((c) => c.id !== id) ?? prev);
    if (id === conversationIdRef.current) {
      if (activeTurnRef.current) abandonActiveTurn();
      setSending(false);
      setConversationId(null);
      setMessages([]);
      setSelectedSourceMessageId(null);
    }
  }

  async function handleDeleteAllConversations() {
    if (!window.confirm(t('chat.confirm.deleteAllConversations'))) return;
    const seq = viewSeqRef.current;
    const deletedIds = new Set([conversationIdRef.current, ...(conversations ?? []).map((c) => c.id)]);

    const result = await deleteJson('/api/conversations');
    if (!result.ok) {
      if (result.error.kind === 'auth_expired') {
        router.replace('/login');
        return;
      }
      setConversationActionError(result.error);
      return;
    }

    setConversationsError(null);
    setConversationActionError(null);
    setConversations([]);
    const openId = conversationIdRef.current;
    if (activeTurnRef.current && seq !== viewSeqRef.current && (openId === null || !deletedIds.has(openId))) {
      void refreshConversations();
      return;
    }
    abandonActiveTurn();
    setSending(false);
    setConversationId(null);
    setMessages([]);
    setSelectedSourceMessageId(null);
  }

  const selectedBot = bots?.find((bot) => bot.id === selectedBotId) ?? null;
  // A bot with `show_sources: false` gets no sources panel or source
  // controls at all; otherwise the panel shows once the user expands it.
  const showSources = selectedBot?.show_sources !== false;
  const sourcesPanelShown = showSources && sourcesPanelOpen;
  const currentScopeLabel = scopeLabel(selectedCollections, collections, t);
  // Knowledge-space names for the colour legend of mixed answers.
  const spaceNames = useMemo(() => new Map((collections ?? []).map((collection) => [collection.slug, collection.name])), [collections]);
  const conversationTitle = conversations?.find((c) => c.id === conversationId)?.title ?? t('chat.newConversation');

  // The right-hand sources panel always follows the latest assistant
  // answer that actually has sources unless the caller explicitly pinned
  // an older one (`selectedSourceMessageId`) — see message-list.tsx's own
  // "In Quellenleiste anzeigen" control and its reset points above.
  const assistantMessages = messages.filter((message) => message.role === 'assistant');
  const latestAnsweredMessage =
    [...assistantMessages].reverse().find((message) => (message.sources?.length ?? 0) > 0) ??
    assistantMessages[assistantMessages.length - 1] ??
    null;
  const activeSourceMessage =
    (selectedSourceMessageId ? assistantMessages.find((message) => message.id === selectedSourceMessageId) : null) ??
    latestAnsweredMessage;

  const isEmptyConversation = messages.length === 0;

  const disclaimer = selectedBot?.disclaimer ? (
    <p
      role="note"
      aria-label={t('chat.disclaimer.label')}
      className="mx-auto flex w-full max-w-[48rem] items-start gap-2 rounded-[var(--radius-control)] bg-[var(--warn-bg)] px-3 py-1.5 text-xs font-medium text-[var(--warn)]"
    >
      <Info className="mt-px h-3.5 w-3.5 flex-none" aria-hidden="true" />
      <span>{selectedBot.disclaimer}</span>
    </p>
  ) : null;

  if (noAccess) return <NoAccess onRetry={retryAccess} />;

  return (
    <CitationHighlightProvider spaceNames={spaceNames}>
    <PassageDialogProvider>
    <div className={sourcesPanelShown ? 'chat-shell' : 'chat-shell chat-sources-collapsed'}>
      <Rail
        conversations={conversations}
        conversationsError={conversationActionError ?? conversationsError}
        selectedConversationId={conversationId}
        onSelectConversation={handleSelectConversation}
        onDeleteConversation={handleDeleteConversation}
        onDeleteAllConversations={handleDeleteAllConversations}
        onNewConversation={handleNewConversation}
        newConversationDisabled={messages.length === 0}
        open={railOpen}
        onClose={closeRail}
        apiAccessEnabled={apiTokensEnabled}
      />

      <main className="flex min-w-0 min-h-0 flex-col">
        <header className="flex min-h-[62px] flex-none items-center gap-3 border-b border-[var(--line)] px-4 sm:px-6">
          <Button
            ref={railToggleRef}
            variant="outline"
            size="sm"
            onClick={() => setRailOpen(true)}
            aria-label={t('chat.header.openRail')}
            aria-expanded={railOpen}
            className="chat-mobile-menu hidden h-10 w-10 flex-none p-0"
          >
            <Menu className="h-4 w-4" aria-hidden="true" />
          </Button>

          <div className="min-w-0 flex-1">
            <h1 className="truncate text-[17px] font-semibold">{conversationTitle}</h1>
            <p className="truncate text-[11px] text-[var(--muted)]">
              {selectedBot?.name ?? t('chat.header.noBotSelected')} · {currentScopeLabel}
            </p>
          </div>

          {showSources && !sourcesPanelOpen ? (
            <Button
              variant="outline"
              size="sm"
              onClick={() => setSourcesPanelOpen(true)}
              aria-expanded={false}
              className="chat-sources-panel-control flex-none gap-1.5"
            >
              <PanelRight className="h-4 w-4" aria-hidden="true" />
              {t('chat.sourcesPanel.open')}
            </Button>
          ) : null}
        </header>

        {/* Bots failing to load is a hard blocker (the composer has
            nothing to send with) — surfaced here, prominently, same as the
            old sidebar did; a collections load failure is far less
            disruptive (retrieval still runs unfiltered) and stays scoped
            to the scope-picker popover that actually needs it instead. */}
        {botsError ? (
          <div className="flex-none px-4 pt-2 sm:px-6">
            <ErrorBanner error={botsError} />
          </div>
        ) : null}

        {/* Empty conversation = start screen: greeting above, composer
            vertically centered between two flexible spacers. The Composer
            stays at the same tree position in both layouts so it is never
            remounted (keeps focus and the textarea node across the first
            send) -- only its variant changes. */}
        {isEmptyConversation ? (
          <div className="flex flex-1 flex-col justify-end px-3 pb-8 pt-6 sm:px-6">
            <h2 className="text-balance text-center text-[1.75rem] font-semibold leading-tight tracking-tight sm:text-[2.5rem]">
              {selectedBot ? t('chat.hero.titleWithBot', { name: selectedBot.name }) : t('chat.hero.title')}
            </h2>
            <p className="mx-auto mt-3 line-clamp-2 max-w-[36rem] text-center text-[15px] text-[var(--muted)]">
              {selectedBot?.description || t('chat.hero.subtitle')}
            </p>
          </div>
        ) : (
          <MessageList
            messages={messages}
            assistantName={selectedBot?.name}
            onResetScopeAndRetry={handleResetScopeAndRetry}
            onClarifyOption={(text) => {
              void sendTurn(text, selectedCollections);
            }}
            onFollowUp={(text) => {
              void sendTurn(text, selectedCollections);
            }}
            selectedSourceMessageId={sourcesPanelShown ? (activeSourceMessage?.id ?? null) : null}
            onSelectForSourcesPanel={(id) => {
              setSelectedSourceMessageId(id);
              setSourcesPanelOpen(true);
            }}
            showSources={showSources}
            onFeedbackChange={(id, feedback) => updateMessage(id, (m) => ({ ...m, feedback }))}
          />
        )}

        {disclaimer ? <div className="flex-none px-3 pb-2 sm:px-6">{disclaimer}</div> : null}

        <Composer
          variant={isEmptyConversation ? 'hero' : 'docked'}
          value={draft}
          onChange={setDraft}
          onSend={handleSend}
          disabled={sending}
          bots={bots}
          selectedBotId={selectedBotId}
          onSelectBot={handleSelectBot}
          llmEndpoints={botEndpoints}
          selectedEndpointId={effectiveEndpointId}
          onSelectEndpoint={setSelectedEndpointId}
          collections={collections}
          collectionsError={collectionsError}
          selectedCollections={selectedCollections}
          onToggleCollection={handleToggleCollection}
          onClearCollections={handleClearCollections}
        />

        {isEmptyConversation ? <div className="min-h-0 flex-[1.4]" aria-hidden="true" /> : null}
      </main>

      {sourcesPanelShown ? (
        <SourcesPanel
          sources={activeSourceMessage?.sources ?? null}
          onCollapse={() => setSourcesPanelOpen(false)}
          messageId={activeSourceMessage?.id}
        />
      ) : null}
    </div>
    </PassageDialogProvider>
    </CitationHighlightProvider>
  );
}
