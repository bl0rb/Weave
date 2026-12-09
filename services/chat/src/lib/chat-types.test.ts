import { describe, expect, it } from 'vitest';
import { applyAgentStatus, buildChatRequestBody, pendingAssistantMessage, scopeLabel, uiMessageFromStored } from '@/lib/chat-types';
import type { ChatStreamStatusEvent, Collection } from '@/types/weave-api';

describe('buildChatRequestBody', () => {
  it('omits both conversation_id and collections when there is no conversation yet and no filter selected', () => {
    const body = buildChatRequestBody({
      botId: 'legal-support',
      message: 'Hallo',
      conversationId: null,
      selectedCollections: [],
    });

    expect(body).toEqual({ bot_id: 'legal-support', message: 'Hallo' });
    expect(body).not.toHaveProperty('conversation_id');
    expect(body).not.toHaveProperty('collections');
  });

  it('sends the chosen LLM endpoint only when one is selected', () => {
    const base = { botId: 'general-assistant', message: 'Hallo', conversationId: null, selectedCollections: [] };

    expect(buildChatRequestBody({ ...base, llmEndpoint: 'tools-llm' }).llm_endpoint).toBe('tools-llm');
    expect(buildChatRequestBody({ ...base, llmEndpoint: null })).not.toHaveProperty('llm_endpoint');
  });

  it('sends continue_search only for a "Weitersuchen" turn', () => {
    const base = { botId: 'legal-support', message: 'Wer unterschreibt?', conversationId: 'c-1', selectedCollections: [] };

    expect(buildChatRequestBody({ ...base, continueSearch: true })).toEqual({
      bot_id: 'legal-support', message: 'Wer unterschreibt?', conversation_id: 'c-1', continue_search: true,
    });
    expect(buildChatRequestBody(base)).not.toHaveProperty('continue_search');
  });

  it('sends the selected collections as the request filter when the sidebar selection is non-empty', () => {
    const body = buildChatRequestBody({
      botId: 'legal-support',
      message: 'Hallo',
      conversationId: null,
      selectedCollections: ['legal-2026', 'hr-docs'],
    });

    expect(body.collections).toEqual(['legal-2026', 'hr-docs']);
  });

  it('never sends collections as an explicit empty array — an empty selection means "no filter", not "matches nothing"', () => {
    const body = buildChatRequestBody({
      botId: 'legal-support',
      message: 'Hallo',
      conversationId: 'conv-1',
      selectedCollections: [],
    });

    expect(body).not.toHaveProperty('collections');
    expect(body.conversation_id).toBe('conv-1');
  });

  it('includes conversation_id and collections together once a conversation exists and a filter is selected', () => {
    const body = buildChatRequestBody({
      botId: 'legal-support',
      message: 'Weiter',
      conversationId: 'conv-1',
      selectedCollections: ['legal-2026'],
    });

    expect(body).toEqual({
      bot_id: 'legal-support',
      message: 'Weiter',
      conversation_id: 'conv-1',
      collections: ['legal-2026'],
    });
  });
});

describe('scopeLabel', () => {
  const COLLECTIONS: Collection[] = [
    { slug: 'legal-2026', name: 'Legal 2026', description: null, public: false },
    { slug: 'hr-docs', name: 'HR Docs', description: null, public: true },
  ];

  it('reads "Alle Bereiche" for an empty selection — the same selection that means "no filter" on the wire', () => {
    expect(scopeLabel([], COLLECTIONS)).toBe('Alle Bereiche');
  });

  it('reads as the collection\'s own name for exactly one selected slug', () => {
    expect(scopeLabel(['legal-2026'], COLLECTIONS)).toBe('Legal 2026');
  });

  it('falls back to the raw slug when the single selected one matches no loaded collection', () => {
    expect(scopeLabel(['gone-slug'], COLLECTIONS)).toBe('gone-slug');
  });

  it('reads as "N Bereiche" for several selected slugs, regardless of whether they resolve', () => {
    expect(scopeLabel(['legal-2026', 'hr-docs'], COLLECTIONS)).toBe('2 Bereiche');
  });

  it('still resolves a single selected name when the collections list has not loaded yet', () => {
    expect(scopeLabel(['legal-2026'], null)).toBe('legal-2026');
  });
});

describe('pendingAssistantMessage', () => {
  it('starts with no progress line and no agent statuses', () => {
    const message = pendingAssistantMessage();
    expect(message.progressLine).toBeNull();
    expect(message.agentStatuses).toEqual([]);
  });
});

describe('applyAgentStatus', () => {
  const started: ChatStreamStatusEvent = {
    type: 'status', stage: 'researching', agent_id: 'it-support', agent_name: 'IT Support',
    state: null, message: 'IT Support wird durchsucht',
  };
  const finished: ChatStreamStatusEvent = { ...started, state: 'complete' };

  it('ignores a non-researching status event (planning/merging/answering have no agent chip)', () => {
    const planning: ChatStreamStatusEvent = {
      type: 'status', stage: 'planning', agent_id: null, agent_name: null, state: null, message: 'Anfrage wird geplant',
    };
    expect(applyAgentStatus([], planning)).toEqual([]);
  });

  it('appends a new chip for a subagent seen for the first time this turn', () => {
    const result = applyAgentStatus([], started);
    expect(result).toEqual([{ agentId: 'it-support', agentName: 'IT Support', state: null }]);
  });

  it('updates that same agent in place once its finish event arrives, never duplicating the chip', () => {
    const afterStart = applyAgentStatus([], started);
    const afterFinish = applyAgentStatus(afterStart, finished);
    expect(afterFinish).toEqual([{ agentId: 'it-support', agentName: 'IT Support', state: 'complete' }]);
  });

  it('keeps a second agent as its own entry alongside the first', () => {
    const hrStarted: ChatStreamStatusEvent = {
      ...started, agent_id: 'hr-support', agent_name: 'HR Support',
    };
    const result = applyAgentStatus(applyAgentStatus([], started), hrStarted);
    expect(result.map((s) => s.agentId)).toEqual(['it-support', 'hr-support']);
  });
});

describe('uiMessageFromStored', () => {
  const base = { content: 'x', sources: null, trace: null, created_at: '2026-11-17T10:00:00Z' };

  it('carries an assistant message id as serverId and its stored feedback', () => {
    const feedback = { rating: 'outdated' as const, comment: 'Stand 2024', updated_at: '2026-11-17T11:00:00Z' };
    const message = uiMessageFromStored({ ...base, id: 42, role: 'assistant', feedback });
    expect(message.id).toBe('42');
    expect(message.serverId).toBe(42);
    expect(message.feedback).toEqual(feedback);
  });

  it('gives a user message no serverId, and an older backend without feedback null', () => {
    expect(uiMessageFromStored({ ...base, id: 41, role: 'user' }).serverId).toBeUndefined();
    expect(uiMessageFromStored({ ...base, id: 42, role: 'assistant' }).feedback).toBeNull();
  });
});
