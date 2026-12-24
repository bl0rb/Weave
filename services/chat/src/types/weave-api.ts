/**
 * Shapes copied field-for-field from Weave-API / Weave-Runtime's own
 * schemas — never guessed from README prose. Sources, in order of truth:
 *
 * - Bot:            Weave-Runtime backend/app/schemas/bot.py `BotSummary`
 *                    (served verbatim by Weave-API's GET /v1/bots).
 * - Collection:     Weave-Retrieval's `CollectionOut`, served verbatim by
 *                    Weave-API's GET /v1/collections (see that route's own
 *                    docstring in Weave-API backend/app/api/collections.py).
 * - Source/*Trace:  Weave-Runtime backend/app/schemas/chat.py, and
 *                    Weave-Runtime's contracts/internal-chat.md (the
 *                    accepted contract Weave-API's own chat routes forward
 *                    close to verbatim — see backend/app/api/chat.py there).
 * - ChatStreamEvent: contracts/internal-chat.md's five SSE event types.
 * - ChatResponseBody: Weave-API backend/app/schemas/chat.py `ChatResponse`.
 *
 * Deliberately isomorphic (no server-only / next imports) — used by Route
 * Handlers, client components, and plain unit tests alike.
 */

export interface Bot {
  id: string;
  name: string;
  description: string | null;
  retrieval: { enabled: boolean };
  /** LLM endpoints the user may pick for this bot, its own first; empty
   * (or absent on an older backend) when the bot offers no choice. */
  llm_endpoints?: LlmEndpoint[];
  /** `false` hides the sources panel and per-answer source controls for
   * this bot (absent on an older backend = shown). */
  show_sources?: boolean;
  /** Short notice shown next to the composer, e.g. "Testsystem – keine
   * verbindlichen Aussagen"; absent/null = none. */
  disclaimer?: string | null;
}

/** Weave-Runtime's `LlmEndpointSummary` (no credentials). */
export interface LlmEndpoint {
  id: string;
  name: string;
  model: string;
  supports_tools?: boolean;
}

/** GET /v1/me — this user's own account summary. `locale` is `null` until
 * the account has ever chosen one explicitly (see /api/session/me and
 * i18n/language-switch.tsx, which persists a change via PUT
 * /v1/me/locale through /api/session/locale). */
export interface MeResponse {
  username: string;
  locale: 'de' | 'en' | null;
  /** Self-service API tokens switched on (SELF_SERVICE_API_TOKENS_ENABLED);
   * absent on an older backend = off. Gates the rail's "API-Zugang". */
  api_tokens_enabled?: boolean;
}

/** Weave-Retrieval's CollectionOut, unchanged. `public` collections are
 * readable by anyone regardless of team. */
export interface Collection {
  slug: string;
  name: string;
  description: string | null;
  public: boolean;
}

/**
 * One chunk actually handed to the LLM for this turn — Weave-Runtime's own
 * `Source` schema (backend/app/schemas/chat.py), verified directly against
 * that module, not guessed from README prose.
 */
export interface Source {
  /** Origin system, e.g. "confluence"; "" if none was reported. */
  source: string;
  original_filename: string | null;
  page_start: number | null;
  page_end: number | null;
  document_version: number | null;
  document_id: string;
  chunk_id: number;
  /** Rerank score if available, else the plain retrieval (RRF) score. */
  score: number | null;
  /** Which signal `score` is: 'rerank' (0..1, safe to show as a percentage)
   * or 'rrf' (a tiny rank-fusion value, NOT a percentage). `null`/absent
   * for an n8n-provider source, whose score semantics are unknown — see
   * Weave-Runtime's Source.score_kind (backend/app/schemas/chat.py). */
  score_kind?: 'rerank' | 'rrf' | null;
  /**
   * The collection this chunk belongs to; `null` for a pre-Collections
   * legacy document with no collection at all. Security-relevant for an
   * n8n-provider bot's turn in particular: Weave-Runtime's own docstring
   * for this field (Source.collection, backend/app/schemas/chat.py) notes
   * that for THAT turn kind, this value is an unverified claim from the
   * n8n flow, checked against the turn's delegation-token scope only
   * server-side — a source that failed that check is dropped before ever
   * reaching here (see `N8nTrace.dropped_sources` on `ChatTrace.n8n`
   * below). By the time a `collection` value reaches this UI it has
   * already passed that check either way, so it is safe to display
   * verbatim, honestly including `null` rather than hiding the field.
   */
  collection: string | null;
  /**
   * Absolute http(s) image URLs found in this chunk's own markdown (e.g.
   * Confluence attachments rewritten to release-artifact URLs at release
   * time). Optional so existing `Source` literals in this codebase's own
   * tests stay valid; rewritten to the chat proxy route before display —
   * see components/chat/source-cards.tsx.
   */
  images?: string[];
  /** The bot's notice for this source's knowledge space (e.g. "Nur intern"),
   * Weave-Runtime's BotConfig.collection_notices; absent/null = none. */
  notice?: string | null;
  /** Provenance (Weave-Runtime's Source, contracts/internal-chat.md): where
   * the document came from, the exact wiki link (http(s) only), who
   * uploaded it and when. Missing for documents released before. 'api' =
   * a record imported from a REST API source; its source_url is only set
   * when the source has a link template. */
  source_kind?: 'upload' | 'confluence' | 'website' | 'api' | 'mail' | string | null;
  source_url?: string | null;
  uploaded_by?: string | null;
  uploaded_at?: string | null;
  /** Website and API imports: when the page or record was fetched (ISO
   * 8601) and, for legal sources, the 'Rechtsstand' the page stated. */
  fetched_at?: string | null;
  legal_status?: string | null;
  /** Set for a knowledge-memory source (ADR-0009): 'document' = a document
   * summary, 'collection' = a knowledge-space overview (its document_id is
   * `collection:<slug>`, not a real document). Absent/null for a chunk. */
  memory_kind?: 'document' | 'collection' | null;
  /** The `[N]` number the answer cites this source by, set when the runtime
   * kept only the cited sources; absent/null = its 1-based position. */
  ref?: number | null;
  /** The answer (or the section of it this source belongs to) cites none of
   * its numbered sources: they were searched, not used (Weave-Runtime's
   * `cited_sources` fallback). Shown as "nicht zitiert", never as evidence.
   * Absent on older answers and agent/n8n turns. */
  uncited?: boolean;
  /** Weave-Ingest job behind the document (Weave-Runtime's Source, v1
   * additive); absent on older answers and n8n sources. */
  source_job_id?: string | null;
  /** The chunk's heading breadcrumb and its position in the document. */
  heading_path?: string[] | null;
  chunk_index?: number | null;
}

export interface RetrievalTrace {
  candidates: number;
  used: number;
  /** Collection slugs actually authorized for this call's search; may
   * contain the sentinel "__none__" for uncollected legacy documents. */
  collections: string[];
  /** `ChatRequestBody.collections` mirrored back unchanged — what THIS
   * caller asked to filter to, as opposed to `collections` above (what was
   * actually searched after that filter was applied on top of the
   * caller's own read-authority). `null`/absent means no filter was sent
   * on this turn — see contracts/internal-chat.md's own field of the same
   * name. Optional here (rather than `| null` required) so every existing
   * trace literal in this codebase's own tests, written before this field
   * existed, stays valid without needing an update. */
  requested_collections?: string[] | null;
  /** Effective hit counts / rerank flag the bot config actually sent to
   * Weave-Retrieval. Optional: older persisted traces lack them. */
  top_k?: number | null;
  final_k?: number | null;
  rerank?: boolean | null;
  /** Weave-Retrieval's own search diagnostics for the search that was used;
   * `null`/absent when no search ran or for older traces. */
  search?: RetrievalSearchTrace | null;
  /** Per-hit metadata + scores (never chunk text). Optional: older traces lack it. */
  hits?: RetrievalHit[];
}

export interface RetrievalSearchTrace {
  vector_candidates: number;
  fulltext_candidates: number;
  fused: number;
  reranked: number;
  returned: number;
  rerank_error: boolean;
  /** The query embedding failed; the results came from the fulltext leg
   * alone. Optional: older traces lack it. */
  embedding_error?: boolean;
  rerank_provider: string | null;
  rerank_model: string | null;
  embedding_model: string | null;
  rrf_k: number | null;
  semantic_weight: number | null;
  lexical_weight: number | null;
  timings_ms: Record<string, number>;
}

export interface RetrievalHitScores {
  vector: number | null;
  fulltext: number | null;
  rrf: number | null;
  rerank: number | null;
}

export interface RetrievalHit {
  rank: number;
  document_id: string;
  chunk_id: number;
  original_filename: string | null;
  title: string | null;
  collection: string | null;
  heading_path: string[];
  page_start: number | null;
  page_end: number | null;
  document_version: number | null;
  chunk_index: number | null;
  language: string | null;
  document_type: string | null;
  quality_grade: string | null;
  scores: RetrievalHitScores;
  /** `false` for hits not handed to the LLM (clarify path, min-score drops). */
  used: boolean;
}

export interface GuardTrace {
  triggered: boolean;
  /**
   * "no_context": retrieval ran but found nothing usable.
   * "no_collections": caller/bot share no readable collection at all —
   * retrieval never even ran.
   * "filter_excluded_all": caller/bot DID share a non-empty readable
   * scope, but THIS turn's own `collections` filter (see
   * `RetrievalTrace.requested_collections` above) narrowed it to nothing
   * — a situation the caller can fix by lifting their own filter, unlike
   * "no_collections" which no selection change can fix.
   * "intake": the bot's intake question, asked before the first knowledge
   * answer — `ChatTrace.clarification` carries its answer options.
   * "blocked_topic": the question matched a blocked topic (`topic`); the
   * answer is the bot's fixed refusal.
   */
  reason: 'no_context' | 'no_collections' | 'filter_excluded_all' | 'clarify' | 'intake' | 'blocked_topic' | null;
  /** Set exactly when `reason === 'blocked_topic'`. Optional: older traces lack it. */
  topic?: string | null;
}

/**
 * Diagnostics for an n8n-provider bot's turn (Weave-Runtime's own
 * `N8nTrace`, backend/app/schemas/chat.py) — present on `ChatTrace.n8n`
 * only for a turn that actually reached n8n at all; `null` covers every
 * turn that never did (any non-n8n bot, or an n8n-provider bot's turn that
 * never got that far — conversational smalltalk, guard-triggered, etc.).
 *
 * `dropped_sources` is, in Weave-Runtime's own words, "the one
 * security-relevant counter this pipeline has reason to surface": how many
 * of the sources an n8n flow reported were DISCARDED because their
 * `collection` (see `Source.collection` above) fell outside the exact
 * scope signed into that turn's delegation token. `0` is the ordinary
 * case. A nonzero value is a concrete signal that this bot's n8n flow is
 * reporting sources it was never actually granted — misconfigured, buggy,
 * or worse — and must be surfaced plainly, not folded into an incidental
 * count.
 */
export interface N8nTrace {
  dropped_sources: number;
}

/**
 * One subagent's own outcome within an agent-mode turn (Weave-Runtime's
 * own `SubagentTrace`, backend/app/schemas/chat.py) — `searches_used`/
 * `hits` mirror that service's own `SubagentResult` field-for-field.
 */
export interface SubagentTrace {
  id: string;
  status: string;
  searches_used: number;
  hits: number;
  memory_lookups?: number;
  // Added later; absent on traces persisted before then.
  name?: string | null;
  facts?: number;
  cited_hits?: number;
  queries?: string[];
  open_points?: string[];
}

/**
 * Diagnostics for an agent-mode bot's turn (Weave-Runtime's own
 * `AgentTrace`) — present on `ChatTrace.agent` only for a turn that
 * actually ran the agent-mode research loop, `null` for every other turn
 * (never for the streaming `trace` event's own initial snapshot either,
 * where the research loop hasn't run yet — see that event's own comment
 * below). `plan`/`followups`/`budget_used` are `'graph'`-mode-only,
 * `null`/`0` for a `mode: 'single'` turn.
 */
export interface AgentTrace {
  mode: string;
  subagents: SubagentTrace[];
  budget: number;
  plan: Record<string, unknown>[] | null;
  followups: number;
  budget_used: number;
}

export interface ChatTrace {
  intent: string;
  confidence: number;
  needs_retrieval: boolean;
  needs_tool: boolean;
  retrieval: RetrievalTrace | null;
  model: string | null;
  router_mode: string;
  timings_ms: Record<string, number>;
  guard: GuardTrace | null;
  /** `null` for every turn that never reached n8n — see `N8nTrace` above. */
  n8n: N8nTrace | null;
  /** `null` for every non-agent-mode turn, and for a streaming turn's own
   * initial `trace` event (the research loop hasn't run yet at that
   * point) — see `AgentTrace` above. */
  agent: AgentTrace | null;
  /** Set exactly when `guard.reason` is 'clarify' or 'intake' — the clarifying
   * question the bot asked instead of answering, plus the candidate
   * documents to offer as one-click follow-ups (see `Clarification`).
   * Optional: traces persisted before this field existed lack it. */
  clarification?: Clarification | null;
  /** Follow-up questions and unanswered parts of a sourced answer — only on
   * the complete trace (the stream's closing `trace` event, a stored
   * message), see `Suggestions`. Optional: older traces lack it. */
  suggestions?: Suggestions | null;
  /** One entry per section when the answer was written by several LLMs, each
   * for its own knowledge spaces. Optional: older traces lack it. */
  sections?: { title: string; collections: string[]; model: string | null; failed: boolean }[] | null;
  /** Names of spaces in scope that were not searched: no LLM may see them. */
  spaces_without_llm?: string[];
}

/** Weave-Runtime's `ChatTrace.suggestions`. Every entry is a standalone
 * question the UI sends verbatim as the next user message: `follow_ups`
 * are answered by the passages the turn retrieved but not yet by the
 * answer. `open_questions` is always empty now and never shown (kept for
 * API compatibility; older stored traces may still carry entries). */
export interface Suggestions {
  follow_ups: string[];
  open_questions: string[];
}

/** One candidate document behind a clarifying question, or one answer to
 * the intake question (`document_id` null). `message` is the ready-made
 * follow-up the UI sends verbatim as the next user message when the option
 * is picked (original question + document, or the intake answer). */
export interface ClarificationOption {
  label: string;
  message: string;
  document_id: string | null;
  collection: string | null;
}

/** Weave-Runtime's `ChatTrace.clarification` — `question` doubles as the
 * turn's answer text; `options` are best-scored first, one per document. */
export interface Clarification {
  question: string;
  options: ClarificationOption[];
}

/**
 * A short, transient progress line for an agent-mode turn (Weave-Runtime's
 * own `ChatStreamStatusEvent`) — sent zero to many times between `trace` and the
 * terminal event, never for a non-agent-mode turn. `message` is a fixed,
 * pre-rendered German string built on the Runtime side; it never carries a
 * prompt, a query, a token, or any private reasoning. `agent_id`/
 * `agent_name` are set only for a `stage: 'researching'` event; `state` is
 * `null` on a stage's own start, and one of the three subagent-result
 * outcomes once a `stage: 'researching'` event reports that subagent's own
 * finished result.
 */
export interface ChatStreamStatusEvent {
  type: 'status';
  stage: 'planning' | 'researching' | 'merging' | 'answering';
  agent_id: string | null;
  agent_name: string | null;
  state: 'complete' | 'partial' | 'failed' | null;
  message: string;
}

/** POST /v1/chat/stream event union (text/event-stream, one per `data:`
 * line), forwarded close to verbatim by Weave-API. Order is always
 * `trace` → (`delta` | `status`)* → (`sources` → `done`) | `error`. */
export type ChatStreamEvent =
  | { type: 'trace'; trace: ChatTrace }
  | { type: 'delta'; text: string }
  | { type: 'sources'; sources: Source[] }
  // `message_id`: the persisted assistant message (Weave-API adds it when
  // persisting) -- the handle for PUT/DELETE /v1/messages/{id}/feedback.
  | { type: 'done'; message_id?: number | null; answer_id?: string | null }
  | { type: 'error'; detail: string }
  // Weave-API's own, after the first `done` of a conversation: the
  // generated conversation title (sent after `done` so the answer is not
  // held back by that extra LLM call).
  | { type: 'title'; title: string }
  | ChatStreamStatusEvent;

/** POST /v1/chat (non-streaming) response body. */
export interface ChatResponseBody {
  conversation_id: string;
  /** Id of the persisted assistant message (feedback handle); absent on an
   * older backend. */
  message_id?: number | null;
  answer_id?: string | null;
  answer: string;
  sources: Source[] | null;
  trace: ChatTrace | null;
}

/** POST /v1/chat and /v1/chat/stream request body (this UI never sends
 * `context` — Weave-API's README mentions it as accepted input, but no
 * schema field or downstream use of it exists in the actual code read for
 * this task, so nothing is invented here).
 *
 * `collections`, field-for-field Weave-API's own `ChatRequest.collections`
 * (backend/app/schemas/chat.py there): a per-request FILTER, never a
 * grant — it can only narrow this caller's own read-authority
 * (bot's configured collections ∩ this caller's team-readable
 * collections, resolved entirely server-side), never widen it, and a
 * slug outside that authority is silently dropped rather than surfacing
 * an error. Omitted entirely (not sent as `[]` or `null`) whenever the
 * sidebar's selection is empty, so "no selection" means byte-for-byte the
 * same "no filter, see everything you're allowed to" behaviour this UI
 * always had — see src/lib/chat-types.ts's `buildChatRequestBody`. */
export interface ChatRequestBody {
  bot_id: string;
  message: string;
  conversation_id?: string;
  collections?: string[];
  /** The user's LLM endpoint choice; omitted = the bot's own endpoint. */
  llm_endpoint?: string;
  /** "Weitersuchen": this turn re-asks an open question of the previous
   * answer across all of the bot's sources (sent without `collections`) and
   * must not be narrowed again. Omitted unless true. */
  continue_search?: boolean;
}

/** One row of Weave-API's GET /v1/conversations (`ConversationSummary`,
 * backend/app/schemas/conversations.py) — the history sidebar's own list.
 * No messages here by design; the full transcript is a follow-up
 * GET /v1/conversations/{id} (see `StoredConversation` below), only
 * fetched once a particular entry is actually opened. */
export interface ConversationSummary {
  id: string;
  bot_id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
}

/** One stored message as Weave-API persisted it (`MessageResponse`,
 * backend/app/schemas/conversations.py) — the shape GET
 * /v1/conversations/{id} returns each entry in, distinct from `UiMessage`
 * (lib/chat-types.ts) which also tracks in-flight streaming state this
 * already-finished, already-persisted shape never has. */
export interface StoredMessage {
  id: number;
  role: 'user' | 'assistant';
  content: string;
  sources: Source[] | null;
  trace: ChatTrace | null;
  created_at: string;
  /** The caller's own rating of this (assistant) message; `null`/absent
   * when unrated or on an older backend. */
  feedback?: MessageFeedback | null;
}

/** Weave-API's answer feedback ratings (app/schemas/feedback.py `Rating`). */
export type FeedbackRating = 'helpful' | 'wrong' | 'outdated';

/** Weave-API's `FeedbackState`: the caller's current rating of one answer. */
export interface MessageFeedback {
  rating: FeedbackRating;
  comment: string | null;
  updated_at: string;
}

/** PUT /v1/messages/{message_id}/feedback request body; `comment` max 2000
 * characters (stripped, blank = none). */
export interface FeedbackRequestBody {
  rating: FeedbackRating;
  comment?: string | null;
}

/** PUT /v1/messages/{message_id}/feedback response (`FeedbackResponse`). */
export interface FeedbackResponseBody extends MessageFeedback {
  message_id: number;
}

/** One chunk of GET /v1/sources/passage (`PassageChunk`,
 * Weave-API backend/app/schemas/sources.py). */
export interface PassageChunk {
  chunk_id: number;
  chunk_index: number | null;
  heading_path: string[];
  page_start: number | null;
  page_end: number | null;
  text: string;
  is_target: boolean;
}

/** GET /v1/sources/passage response (`PassageResponse`): the cited chunk
 * plus up to `context` neighbours on each side, oldest index first.
 * `source_url` is already restricted to http(s) by Weave-API. */
export interface PassageResponse {
  document_id: string;
  source_job_id: string | null;
  title: string | null;
  original_filename: string | null;
  document_version: number | null;
  source_kind: string | null;
  source_url: string | null;
  collection: string | null;
  target_chunk_id: number;
  chunks: PassageChunk[];
}

/** GET /v1/conversations/{id} response body (`ConversationResponse`,
 * backend/app/schemas/conversations.py) — messages ordered oldest-first,
 * exactly the order a transcript reads in. */
export interface StoredConversation {
  id: string;
  bot_id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
  messages: StoredMessage[];
}
