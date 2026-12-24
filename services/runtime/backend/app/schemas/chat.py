"""Request/response shapes for POST /internal/chat (see app/api/internal.py).

The route itself is a 501 placeholder for now -- these schemas exist so
Weave-API (the eventual caller) can integration-test the request/response
contract and the auth layer (app/core/auth.py) before the actual intent
routing / retrieval / LLM / response-guard pipeline (see README's "Zweck")
is filled in during a later stage, exactly like Weave-Retrieval's own
app/schemas/search.py did for that service's `/api/v1/search` route.
"""

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.answer_images import release_artifact_path

# Fixed request budgets: one turn must never carry enough text to tie up the
# single-process runtime (router regexes, prompt assembly, LLM context).
# Well above Weave-API's own /v1/chat limit and history cap.
MAX_MESSAGE_CHARS = 32_000
MAX_HISTORY_MESSAGES = 100


class ChatMessage(BaseModel):
    role: Literal['user', 'assistant']
    content: str = Field(max_length=MAX_MESSAGE_CHARS)
    # Assistant turns: the knowledge spaces this answer is based on
    # ('__none__' for documents without one, [] for none at all), so it is
    # only shown to an LLM that may see them (ADR 0011). None = unknown.
    collections: list[str] | None = None


class ChatUser(BaseModel):
    # All three optional: an anonymous/system-initiated chat has no user id,
    # and `team` is what BotConfig.permissions.teams (app/schemas/bot.py) is
    # checked against once bot-selection/permission enforcement is
    # implemented -- unset means the caller didn't propagate a team, not
    # "member of every team". `team`/`teams` carry stable Weave-Ingest team
    # ids, compared as opaque strings -- never team names.
    id: str | None = None
    team: str | None = None
    teams: list[str] | None = None
    # The caller's Weave-Ingest user id -- NOT the same as `id` above (this
    # gateway's own local user id, a different UUID space). Used ONLY to
    # resolve a per-person Collections grant (`read_users`) via
    # `retrieval_client.list_collections(..., user=...)`, since that ACL is
    # keyed on Weave-Ingest user ids specifically. Unset means the gateway
    # had no known Weave-Ingest identity for this caller (e.g. a locally-
    # provisioned account with no Ingest login) -- only the public + team
    # parts of Collections readability apply then, never a wildcard.
    subject: str | None = None
    # Weave-Ingest administrators may use every bot (ADR 0008), like they
    # may manage every knowledge space. Propagated by the gateway.
    is_admin: bool = False
    # Whether this turn comes from the Weave chat itself (Weave-API's
    # /v1/chat routes) -- only then are "Nur im Chat" knowledge spaces
    # readable. Default False (fail closed): the OpenAI-compatible API and
    # any other caller never see them.
    chat_channel: bool = False
    # 'technical': a technical identity (contracts/technical-identities.md),
    # an external system an admin gave exactly the bots in `allowed_bots` and
    # the knowledge spaces in `allowed_collections`. Those two lists are its
    # only rights; for a person ('user', the default) both are ignored.
    # `id` is then the identity's id, `username` its name.
    kind: Literal['user', 'technical'] = 'user'
    allowed_collections: list[str] = Field(default_factory=list, max_length=1_000)
    allowed_bots: list[str] = Field(default_factory=list, max_length=1_000)

    @model_validator(mode='after')
    def _technical_has_no_personal_rights(self) -> 'ChatUser':
        # Dropped here rather than checked at every use: no team, person
        # grant, admin right or "Nur im Chat" access may ever add to a
        # technical identity's grant, whatever the caller sent. `teams=[]`
        # (not None) means "no team", so nothing falls back to a bot's teams.
        if self.kind == 'technical':
            self.team, self.teams, self.subject = None, [], None
            self.is_admin = self.chat_channel = False
        return self

    @property
    def effective_teams(self) -> list[str]:
        return list(self.teams) if self.teams is not None else ([self.team] if self.team else [])

    # A human-readable display name, propagated (optionally -- unset is a
    # normal, common case, not just an anonymous chat) alongside `id`/`team`
    # by whatever gateway resolved this caller's identity. Unlike `id`/
    # `team`, no part of THIS service's own pipeline (routing, retrieval,
    # permissions) ever reads it -- it exists purely for
    # app/services/delegation.py's `mint_delegation_token` to embed as the
    # delegation-token payload's own `username` field (see that module's
    # docstring), for an external agent flow (n8n, contracts/n8n-flow.md)
    # to show/log/audit against, since a bare user id is rarely a useful
    # label for a human reading an agent-flow's own execution log.
    username: str | None = None


class ChatRequest(BaseModel):
    bot_id: str = Field(max_length=255)
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    history: list[ChatMessage] = Field(default_factory=list, max_length=MAX_HISTORY_MESSAGES)
    user: ChatUser = Field(default_factory=ChatUser)
    # Per-request Collections FILTER, never a grant -- see
    # app/services/chat.py's `resolve_collection_scope` docstring for the
    # exact contract. `None` (the default) means "no filter": today's
    # behaviour, byte-for-byte unchanged. A non-`None` list is intersected
    # AFTER this bot+caller's own read-authority has already been resolved
    # (`bot.retrieval.collections ∩ what user.team may read`) -- it can only
    # ever narrow that scope further, never widen it, and a slug named here
    # that already falls outside that scope is silently dropped (never an
    # error, never a hint that the slug even exists). `[]` is a valid,
    # distinct filter of its own -- "match nothing" -- not the same as
    # omitting the field entirely.
    collections: list[str] | None = Field(default=None, max_length=1_000)
    # A user's per-chat LLM endpoint choice; must be the bot's own
    # endpoint or one of its `model.endpoints` (app/services/chat.py's
    # `_resolve_llm_endpoint`). None = the bot's own endpoint.
    llm_endpoint: str | None = None
    # "Weitersuchen": the client re-asks one open question
    # (`ChatTrace.suggestions.open_questions`) across every source this bot
    # and caller may read -- it sends no `collections` filter for it. True
    # additionally keeps this turn from being narrowed again: no knowledge-
    # memory focus on a few documents, no clarifying question instead of an
    # answer, and a retrieval-enabled bot searches even when the router
    # would have answered without a search. Never widens the rights scope.
    continue_search: bool = False
    benchmark: bool = False


class Source(BaseModel):
    """One retrieved chunk backing an answer. Mirrors the caller-relevant
    fields of Weave-Retrieval's own SearchResult (app/schemas/search.py in
    that service) -- `document_id`/`chunk_id` keep that service's exact
    types (`str`/`int`) since a Source's data IS a SearchResult's, just
    reshaped for a chat response instead of a raw search response.
    """

    source: str
    original_filename: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    document_version: int | None = None
    document_id: str
    chunk_id: int
    score: float | None = None
    # Which signal `score` above is: 'rerank' (0..1, a percentage is
    # meaningful) or 'rrf' (a tiny rank-fusion value, NOT a percentage).
    # None for an n8n-provider source, whose score semantics are unknown.
    score_kind: Literal['rerank', 'rrf'] | None = None
    # Mirrors Weave-Retrieval's own SearchResult.collection (app/schemas/
    # search.py in that service) -- `None` for a pre-Collections legacy
    # document with no collection at all, exactly like that field. For a
    # retrieval-backed knowledge turn this is filled in by
    # app/services/chat.py's `_to_source` from `RetrievedChunk.collection`
    # (app/services/retrieval_client.py), itself echoing Weave-Retrieval's
    # own field verbatim -- see that client's own docstring.
    #
    # For an n8n-provider bot's turn this field carries whatever an n8n
    # flow's own `sources` entry claims (contracts/n8n-flow.md) -- and
    # UNLIKE a retrieval-backed Source, that claim is never pre-verified by
    # anything on this side before it reaches this model: n8n's flow could
    # be misconfigured, buggy, or compromised, so `bot_graph._n8n_call` checks
    # every reported source's `collection` against the exact scope signed
    # into that turn's own delegation token AFTER parsing (see that
    # function's own docstring and contracts/n8n-flow.md's "Quellen sind
    # eine Behauptung, keine Berechtigung") -- a source whose `collection`
    # falls outside that scope is dropped before ever reaching a caller,
    # never trusted on the strength of this field alone.
    collection: str | None = None
    # The bot's notice for this source's knowledge space
    # (BotConfig.collection_notices), e.g. "Nur intern"; None = no notice.
    notice: str | None = None
    # Release-artifact images of this chunk's own markdown (e.g. Confluence
    # attachments rewritten to release-artifact URLs at release time), each
    # as the host-less path `/api/v1/portal/releases/{id}/artifacts/{file}`
    # -- see app/services/chat_common.py's `_images_for`. Every other image
    # URL is dropped, also from an n8n flow's own claim (`_artifact_images_
    # only`, app/core/answer_images.py). Empty for a chunk with no images,
    # deduplicated, capped at 8.
    images: list[str] = Field(default_factory=list)
    # Provenance (Weave-Ingest frontmatter via Knowledge/Retrieval): 'upload'
    # | 'confluence' | 'website' | 'api' | 'mail', the exact wiki page link
    # (http(s) only), who uploaded the document and when (ISO 8601). None for
    # documents released before provenance existed, and for n8n sources that
    # do not report it.
    source_kind: str | None = None
    source_url: str | None = None
    uploaded_by: str | None = None
    uploaded_at: str | None = None
    # Website and API imports ('website' / 'api' source_kind): when the page
    # or record was fetched (ISO 8601) and, for legal sources, the
    # 'Rechtsstand' the page stated.
    fetched_at: str | None = None
    legal_status: str | None = None
    # ADR-0009: set when this source is a knowledge-memory entry rather than
    # a chunk -- 'document' (a document summary, `chunk_id` 0) or
    # 'collection' (a knowledge-space overview, `document_id`
    # 'collection:<slug>', `chunk_id` 0). None for every chunk source.
    memory_kind: Literal['document', 'collection'] | None = None
    # The `[N]` number the answer cites this source by (app/services/
    # chat.py's `cited_sources`) -- set when the answer cites by number and
    # uncited sources were dropped, so the kept ones keep the numbers used
    # in the text. None otherwise: the 1-based position is its number.
    ref: int | None = None
    # True when the turn numbered its sources but the answer cites none of
    # them (`cited_sources`' fallback): the sources were searched, not used
    # -- e.g. an answer from the system prompt's space list. A client shows
    # them as "nicht zitiert", never as evidence. False otherwise, also for
    # agent and n8n turns, which do not number their sources.
    uncited: bool = False
    # Stable document identity and chunk position, echoed from Weave-
    # Retrieval's SearchResult (app/services/retrieval_client.py's
    # `RetrievedChunk`) by chat_common.py's `_to_source`: `source_job_id` is
    # Weave-Ingest's job id behind this document version
    # (`Document.source_job_id`, stable across re-indexing unlike
    # `document_id`; the id golden sets and quality signals refer to), `heading_path`/`chunk_index` locate the chunk inside it.
    # None for memory/n8n sources and for an older Retrieval that omits them.
    source_job_id: str | None = None
    heading_path: list[str] | None = None
    chunk_index: int | None = None
    lineage_id: str | None = None
    citation_id: str | None = None

    @field_validator('source_url')
    @classmethod
    def _web_link_only(cls, value: str | None) -> str | None:
        # Clients render this as a link; an n8n flow's own claim is not
        # pre-verified (see `collection` above), so nothing but http(s).
        return value if isinstance(value, str) and value.startswith(('https://', 'http://')) else None

    @field_validator('images')
    @classmethod
    def _artifact_images_only(cls, value: list[str]) -> list[str]:
        # Clients load these as <img>; any other host would receive the
        # reader's request.
        paths = (release_artifact_path(url) for url in value)
        return list(dict.fromkeys(path for path in paths if path is not None))


class RetrievalSearchTrace(BaseModel):
    """Weave-Retrieval's own `SearchResponse.trace` for the search this turn
    actually used, copied best-effort (an older Retrieval omits the newer
    fields; every field is defaulted). `embedding_error` is True when the
    query embedding failed and the search answered from the fulltext leg
    alone (Weave-Retrieval's own flag; False from an older Retrieval)."""

    vector_candidates: int = 0
    fulltext_candidates: int = 0
    fused: int = 0
    reranked: int = 0
    returned: int = 0
    rerank_error: bool = False
    embedding_error: bool = False
    rerank_provider: str | None = None
    rerank_model: str | None = None
    embedding_model: str | None = None
    rrf_k: int | None = None
    semantic_weight: float | None = None
    lexical_weight: float | None = None
    timings_ms: dict[str, float] = Field(default_factory=dict)
    index_version: str | None = None


class RetrievalHitScores(BaseModel):
    """Mirrors Weave-Retrieval's SearchScores."""

    vector: float | None = None
    fulltext: float | None = None
    rrf: float | None = None
    rerank: float | None = None


class RetrievalHit(BaseModel):
    """One chunk Weave-Retrieval returned for this turn -- metadata and
    scores only, never the chunk text. `used` is True exactly when the
    chunk was handed to the LLM (survived `min_score`); False for a
    `min_score` drop and for every hit of a `clarify` turn."""

    rank: int
    document_id: str
    chunk_id: int
    # Weave-Ingest job id behind the document (see `Source.source_job_id`);
    # None when an older Weave-Retrieval does not send it.
    source_job_id: str | None = None
    lineage_id: str | None = None
    citation_id: str | None = None
    original_filename: str | None = None
    title: str | None = None
    collection: str | None = None
    heading_path: list[str] = Field(default_factory=list)
    page_start: int | None = None
    page_end: int | None = None
    document_version: int | None = None
    chunk_index: int | None = None
    language: str | None = None
    document_type: str | None = None
    quality_grade: str | None = None
    tags: list[str] = Field(default_factory=list)
    classification: str | None = None
    scores: RetrievalHitScores = Field(default_factory=RetrievalHitScores)
    used: bool = False
    cited: bool | None = None


class RetrievalTrace(BaseModel):
    # candidates: how many chunks Weave-Retrieval returned for this bot's
    # query. used: how many of those actually backed the returned answer
    # (e.g. after the LLM/guard discarded some as irrelevant) -- used <=
    # candidates always.
    candidates: int
    used: int
    # The Collections-contract slugs actually authorized for this call
    # (app/services/chat.py's `resolve_collection_scope`) -- what was sent
    # as Weave-Retrieval's own `SearchRequest.allowed_collections`. `[]`
    # exactly when the guard fired with `reason='no_collections'` (see
    # GuardTrace below) -- `resolve_collection_scope` resolved zero
    # collections the caller may read, so `candidates`/`used` are also both
    # `0` in that case, and no search call was made at all. Never `null`:
    # this pipeline never calls Weave-Retrieval without SOME concrete
    # collection boundary once retrieval actually runs -- see that
    # function's own docstring for why "unrestricted" is never one of this
    # field's values here.
    #
    # May additionally contain `'__none__'` (app/services/chat.py's
    # NO_COLLECTION_SENTINEL, mirroring Weave-Retrieval's identically-named
    # one) alongside any real slugs -- present exactly when
    # `bot.retrieval.include_uncollected` (app/schemas/bot.py, default
    # `True`) kept pre-Collections legacy documents (`Document.
    # collection_slug IS NULL`) in scope for this call. Its presence here is
    # what lets a caller tell, purely from the trace, whether an
    # Altbestand-inclusive search was actually made for this turn.
    collections: list[str] = Field(default_factory=list)
    # `ChatRequest.collections` verbatim, unchanged -- what the CALLER asked
    # to be filtered to for this turn, as opposed to `collections` above
    # (what was actually, effectively searched once that request is
    # intersected with this bot+caller's own read-authority -- see
    # app/services/chat.py's `resolve_collection_scope`). `None` exactly
    # when the caller sent no filter at all, matching `ChatRequest.
    # collections`'s own "None = no filter" default -- distinguishable from
    # `[]`, an explicit "match nothing" filter. A caller can tell from these
    # two fields together whether a filter was requested at all, and -- when
    # `guard.reason == "filter_excluded_all"` -- exactly which filter is
    # responsible for the empty `collections` result.
    requested_collections: list[str] | None = None
    # The standalone query the history-aware rewrite (`bot.retrieval.
    # query_rewrite`, app/services/chat.py's `_rewrite_query`) actually
    # sent to Weave-Retrieval INSTEAD of `ChatRequest.message` -- `None`
    # whenever the raw message was searched (rewrite disabled, no history,
    # rewrite failed or came back identical/implausible). Lets a caller see
    # exactly what was searched when a follow-up question was expanded.
    rewritten_query: str | None = None
    # ADR-0009 §10a: the document ids the knowledge memory ranked for this
    # question and the chunk search was then focused on
    # (`SearchFilters.document_ids`). `None` whenever the search ran
    # unfocused -- memory off, bot filters, memory empty or unavailable,
    # or the focused search found nothing and the unfocused retry ran.
    focus_documents: list[str] | None = None
    # The effective `top_k`/`final_k` of this turn's search (the bot's
    # `retrieval.top_k`/`final_k` if set, else the value Weave-Retrieval's
    # `search` trace reports, else `None`) and the bot's `rerank` as sent;
    # `None` when no search ran.
    top_k: int | None = None
    final_k: int | None = None
    rerank: bool | None = None
    # Weave-Retrieval's own trace for the search actually used (`None` when
    # no search ran or Retrieval sent none) and the hits it returned,
    # best first -- see RetrievalSearchTrace/RetrievalHit above.
    search: RetrievalSearchTrace | None = None
    hits: list[RetrievalHit] = Field(default_factory=list)


class ClarificationOption(BaseModel):
    """One candidate document the bot offers back when it asks a clarifying
    question (see `Clarification`). `message` is the ready-made follow-up a
    client sends verbatim as the next user message when this option is
    picked -- the original question plus the document, so the next turn's
    retrieval lands on it even without `retrieval.query_rewrite`."""

    label: str
    message: str
    # None for an intake answer option (`GuardTrace.reason == 'intake'`),
    # which names no document.
    document_id: str | None = None
    collection: str | None = None


class Clarification(BaseModel):
    """The clarifying question the response guard asked INSTEAD of an
    answer (`GuardTrace.reason == 'clarify'`, `bot.guard.clarify_below` --
    app/schemas/bot.py): `question` is also the turn's `answer` text, the
    `options` are the candidate documents behind the weak hits, best score
    first, deduplicated by document."""

    question: str
    options: list[ClarificationOption]


class Suggestions(BaseModel):
    """What the chat offers under a sourced answer (one extra LLM call,
    app/services/chat.py's `_suggestions`; `bot.suggestions`). Each entry is
    a standalone question a client sends verbatim as the next user message.
    `follow_ups`: up to three questions whose answer is in the passages this
    turn retrieved but not yet in the answer. `open_questions`: always empty
    now -- questions the sources did not answer were rarely answerable on a
    second search; the field stays for API compatibility."""

    follow_ups: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


class GuardTrace(BaseModel):
    """Whether BotConfig.guard (app/schemas/bot.py) forced a fixed reply
    instead of the LLM's own answer for this turn. Four possible `reason`s:

    - `'clarify'`: retrieval returned hits, but every rerank score stayed
      below `bot.guard.clarify_below` -- the reply is the bot's
      `clarify_question`, and `ChatTrace.clarification` carries the
      candidate documents to offer. Fires before `min_score`/`no_context`.

    - `'no_context'`: retrieval actually ran but returned nothing usable
      (`bot.guard.require_sources` and zero chunks came back). Replies with
      `bot.guard.no_context_reply`.
    - `'no_collections'`: `resolve_collection_scope` (app/services/chat.py)
      found no Collection this caller may read at all that this bot is also
      configured to use -- retrieval never even ran in that case (see
      RetrievalTrace above). Unlike `'no_context'`, this one fires
      regardless of `bot.guard.require_sources`: a retrieval-backed bot must
      never search without a concrete Collections boundary in force, so
      there is nothing for `require_sources` to opt out of here. Also
      replies with `bot.guard.no_context_reply` -- same reply text as
      `'no_context'`, since both mean "nothing to search/found" from this
      caller's own read-authority alone, before any request-level filter is
      even considered.
    - `'filter_excluded_all'`: this caller/bot COULD read at least one
      Collection (the `'no_collections'` case above did NOT apply), but
      `ChatRequest.collections` (see that field's own docstring) named only
      Collections outside that scope, so the caller's OWN filter -- not a
      lack of read-authority -- is what emptied the result.
      Deliberately a DIFFERENT `reason` from `'no_collections'`, and a
      DIFFERENT fixed reply text (not `bot.guard.no_context_reply`, see
      app/services/chat.py's own `_FILTER_EXCLUDED_ALL_REPLY`): "you have no
      access at all" and "your own selection doesn't overlap with what
      you're allowed to see" are different, actionable conditions for
      whatever surface is showing this reply to the human on the other end
      -- the former is nothing the caller can fix by picking differently,
      the latter is. See RetrievalTrace's own `requested_collections` field
      for how a caller can tell exactly which filter was responsible.

    - `'blocked_topic'`: the message matched one of `bot.guard.
      blocked_topics` (app/services/router.py) -- replies with `bot.guard.
      blocked_topic_reply`, no retrieval and no answering LLM call; `topic`
      names the matched topic.
    - `'intake'`: the bot's intake question (`bot.intake`, app/services/
      intake.py) is still unanswered -- the reply is that question, and
      `ChatTrace.clarification` carries its answer options.

    `False`/`None` for every other outcome (guard disabled for this bot, or
    sources were found and the LLM's answer was returned as-is)."""

    triggered: bool = False
    reason: str | None = None
    # Set exactly when `reason == 'blocked_topic'`.
    topic: str | None = None


class N8nTrace(BaseModel):
    """Diagnostics for an n8n-provider bot's turn (contracts/n8n-flow.md,
    app/services/chat.py's `bot_graph._n8n_call`) -- currently just the one
    security-relevant counter this pipeline has reason to surface: how many
    of the `sources` an n8n flow reported back were DROPPED because their
    `collection` fell outside the exact scope signed into that turn's own
    delegation token (see contracts/n8n-flow.md's "Quellen sind eine
    Behauptung, keine Berechtigung" and `Source.collection`'s own
    docstring). `0` is the ordinary case -- every reported source's
    collection (including a source reporting no collection at all, checked
    against the NO_COLLECTION_SENTINEL rule) was already within scope, so
    nothing was dropped. A caller/operator seeing a nonzero value here
    across many turns for one bot has a concrete signal that bot's n8n flow
    is misconfigured, buggy, or worse -- reporting sources its own
    delegation token was never actually granted.

    Present on `ChatTrace.n8n` ONLY for a turn that actually reached n8n at
    all (i.e. never for a V1-unsupported/guard-triggered-before-n8n/
    conversational-smalltalk outcome of an n8n-provider bot, and never for
    any non-n8n bot) -- `None` on `ChatTrace.n8n` covers every one of those
    "there was nothing to check" cases uniformly, exactly like `retrieval`
    being `None` covers "no retrieval call was made" above.
    """

    dropped_sources: int = 0


class SubagentTrace(BaseModel):
    """One subagent's own outcome within an agent-mode turn (see
    `AgentTrace` below) -- `id`/`status`/`searches_used` mirror
    app/services/agents.py's `SubagentResult` field-for-field, `hits` is
    `len(SubagentResult.hits)` (how many distinct retrieved chunks backed
    this subagent's own facts), not the final deduplicated `ChatResponse.
    sources` count."""

    id: str
    status: str
    searches_used: int
    hits: int
    # ADR-0009 §10b: how many `memory_lookup` tool calls this subagent
    # made (0 whenever the memory is off or the tool was not offered).
    memory_lookups: int = 0
    # Display name from the bot config (`None` if the subagent is gone).
    name: str | None = None
    # Facts the subagent returned, and how many of its hits they cite.
    facts: int = 0
    cited_hits: int = 0
    # The queries it sent to Weave-Retrieval, in order, and its open
    # points. Trace only: never part of a `status` event.
    queries: list[str] = Field(default_factory=list)
    open_points: list[str] = Field(default_factory=list)


class AgentTrace(BaseModel):
    """Diagnostics for an agent-mode bot's turn (the agent mode's
    `trace.agent`, app/services/chat.py's `bot_graph._agent_single`) --
    present on `ChatTrace.agent` ONLY for a turn that actually ran the
    agent-mode research loop (never for a non-agent-mode bot, and never for
    the STREAMING `trace` event of a deferred agent turn -- see
    `bot_graph.TurnState.agent_trace`'s own docstring for why that mirrors
    `N8nTrace`'s identical "not yet known at trace-emission time"
    posture). `mode` is always `'single'` in this rollout round (one
    subagent researched per turn -- see app/services/chat.py's own
    agent-turn docstring); a later rollout round's multi-subagent
    orchestration is expected to add further values here rather than
    replace this one. `budget` is `bot.agent.limits.budget_searches`
    (app/schemas/bot.py) -- the turn-wide search budget configured for this
    bot, reported alongside each subagent's own `searches_used` so a caller
    can see how much of it this turn actually spent.
    """

    mode: str = 'single'
    subagents: list[SubagentTrace] = Field(default_factory=list)
    budget: int = 0
    # The three fields below are `'graph'`-mode-only (app/services/agent_graph.py) --
    # `None`/`0` for every `mode='single'` turn, exactly like `n8n_trace`
    # stays `None` for a non-n8n bot. `plan` is the main agent's own
    # resolved `research_area(agent_id, question)` calls for this turn (one
    # dict per subquestion, `{'agent_id': ..., 'subquestion': ...}`) --
    # internal reasoning/prompts themselves are never exposed,
    # only which agent got which subquestion. `followups` is how many follow-up research ROUNDS
    # actually ran (bounded by `AgentLimits.max_followups`); `budget_used`
    # is how much of `budget` (`AgentLimits.budget_searches`) this turn
    # actually spent, summed across every subagent and every round.
    plan: list[dict] | None = None
    followups: int = 0
    budget_used: int = 0


class SectionTrace(BaseModel):
    """One part of an answer written by its own LLM (ADR 0011)."""

    title: str
    collections: list[str] = Field(default_factory=list)
    model: str | None = None
    failed: bool = False


ChatOutcome = Literal['answered', 'clarify', 'no_context', 'refused', 'other']


class TokenUsage(BaseModel):
    input_tokens: int
    output_tokens: int


class ChatTrace(BaseModel):
    intent: str
    confidence: float
    needs_retrieval: bool
    needs_tool: bool
    # None exactly when needs_retrieval is False -- no retrieval call was
    # made, so there is nothing to report candidates/used for.
    retrieval: RetrievalTrace | None = None
    model: str | None = None
    router_mode: str
    timings_ms: dict[str, float] = Field(default_factory=dict)
    guard: GuardTrace | None = None
    # See N8nTrace's own docstring -- None for every non-n8n turn and for an
    # n8n-provider bot's own outcomes that never actually reached n8n
    # (conversational smalltalk, any pipeline failure before the webhook
    # call).
    n8n: N8nTrace | None = None
    # See AgentTrace's own docstring -- None for every non-agent-mode turn,
    # and for a deferred (streaming) agent turn's own initial `trace` event
    # (the research loop hasn't run yet at that point).
    agent: AgentTrace | None = None
    # Set exactly when `guard.reason` is 'clarify' or 'intake' -- see
    # Clarification.
    clarification: Clarification | None = None
    # Only on the complete trace (the blocking response, the stream's
    # closing `trace` event) of a sourced, unguarded answer -- see
    # Suggestions. None whenever the feature is off for the bot, for n8n
    # bots, guard outcomes, failed turns, or when the extra call produced
    # nothing usable.
    suggestions: Suggestions | None = None
    # Set when the question touched spaces with different LLM access: the
    # answer then has one section per access, in this order.
    sections: list[SectionTrace] | None = None
    # Names of spaces in scope that were not searched because no LLM may see
    # them yet (no own access, the global one not approved).
    spaces_without_llm: list[str] = Field(default_factory=list)
    # The knowledge spaces ('__none__' = documents without one) whose content
    # the answering LLM had before it: in the prompt, the search results or
    # earlier answers. More than the cited sources show; `ChatMessage.
    # collections` is built from it. None: an older Weave-Runtime.
    content_spaces: list[str] | None = None
    outcome: ChatOutcome | None = None
    usage: TokenUsage | None = None
    bot_version: str | None = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[Source] = Field(default_factory=list)
    trace: ChatTrace


# --- POST /internal/chat/stream ------------------------------------------
#
# The streaming counterpart to ChatResponse above -- see
# app/services/chat.py's `handle_chat_stream`/`_stream_prepared_turn` and
# app/api/internal.py's own `/internal/chat/stream` route for how these are
# produced, and contracts/internal-chat.md for the full event-ordering
# guarantee (`trace` once, before any `delta`; then zero or more `delta`;
# then either `sources` + `done`, or a single terminal `error` in place of
# both). Each is serialized as exactly one SSE line, `'data: <json>\n\n'`,
# by the route itself -- these models are the JSON payload of that line,
# not the SSE framing.
#
# Five distinct models (a discriminated union via each one's own literal
# `type`) rather than one model with a bunch of optional fields: a `delta`
# event has no business carrying a `trace`/`sources`/`detail` field at all,
# and modelling that with Optionals would let a caller construct/receive a
# nonsensical event (e.g. `type='delta'` with a `sources` list attached)
# that this schema itself should simply make unrepresentable.


class ChatStreamTraceEvent(BaseModel):
    """Sent first, before any `ChatStreamDeltaEvent`, and once more as the
    closing event right before `sources` (bot_graph.py's `_finish`) with
    the complete trace the blocking route returns -- agent research,
    answering model, llm_ms/total_ms, and `ttft_ms` (time from the start
    of the turn to the first `delta` written, on any path; absent when no
    delta went out and on the blocking route). A consumer keeps the last
    one. The opening event is the same
    `ChatTrace` shape ChatResponse.trace carries, with one deliberate
    difference: `trace.timings_ms` here can only ever hold the metrics
    already known at this point in the pipeline (`prepare_context_ms`,
    `router_ms`, and `retrieval_ms` when a knowledge turn actually ran) --
    `llm_ms`/`ttft_ms`/`total_ms` all depend on generation, which by
    definition hasn't happened yet when THIS event goes out (see ChatTrace's own
    docstring, which describes the non-streaming response's stricter
    "always present" guarantee for llm_ms/total_ms; that guarantee does not carry
    over to this event)."""

    type: Literal['trace'] = 'trace'
    trace: ChatTrace


class ChatStreamDeltaEvent(BaseModel):
    """One incremental piece of the answer text, in emission order.
    Concatenating every `ChatStreamDeltaEvent.text` from one stream, in the
    order received, reconstructs the exact same string ChatResponse.answer
    would have carried for an identical, non-streaming request -- a
    streamed turn never changes WHAT is said, only how it is delivered."""

    type: Literal['delta'] = 'delta'
    text: str


class ChatStreamSourcesEvent(BaseModel):
    """Sent exactly once, after the last `ChatStreamDeltaEvent` (there is no
    later point at which sources could still be sent, since `done` follows
    immediately) -- the same `Source` list ChatResponse.sources would have
    carried for an identical, non-streaming request (`[]` for a guard-
    triggered or V1-unsupported turn, exactly like that response)."""

    type: Literal['sources'] = 'sources'
    sources: list[Source] = Field(default_factory=list)


class ChatStreamDoneEvent(BaseModel):
    """Terminal event on a stream that completed without error. Nothing
    follows it."""

    type: Literal['done'] = 'done'


StreamErrorCode = Literal['llm_unavailable', 'llm_failed', 'internal']
StreamErrorStage = Literal['retrieval', 'generation', 'unknown']


class ChatStreamErrorEvent(BaseModel):
    """Sent INSTEAD OF `sources`+`done` when generation fails partway
    through a stream that has already committed to `200 OK`/
    `text/event-stream` (a real LLM provider's LLMError, raised mid-stream,
    app/services/llm.py) -- the one failure mode this contract cannot map to
    an HTTP status the way every /internal/chat error response does, simply
    because the response is no longer in a position to change its status by
    the time generation can fail (see app/api/internal.py's own docstring
    and contracts/internal-chat.md's stream section). Nothing follows this
    event either."""

    type: Literal['error'] = 'error'
    detail: str
    code: StreamErrorCode | None = None
    stage: StreamErrorStage | None = None


class ChatStreamStatusEvent(BaseModel):
    """A short, human-readable progress line for an agent-mode turn -- sent
    zero to many times between `trace` and the terminal event (`done`/
    `error`), never for a non-agent-mode turn. `message` is a fixed,
    pre-rendered German string built from config on the Runtime side
    (e.g. '<Subagent-Name> wird durchsucht', 'Ergebnisse werden
    zusammengeführt', 'Antwort wird formuliert') -- exactly like
    `bot.guard.no_context_reply` already ships fixed German text from this
    service. It NEVER carries a prompt, a query, a token, or any private
    reasoning: `stage`/`agent_id`/`agent_name`/`state` are the only
    structured fields, purely for a UI to key a chip/label off of, and
    `message` is always safe to show verbatim.

    `stage` is which phase of the agent-mode turn this status describes;
    `agent_id`/`agent_name` are set only for a `stage='researching'` event
    (identifying which subagent), `None` for `planning`/`merging`/
    `answering`. `state` is `None` for a stage's own start ("work has
    begun"); `'complete'`/`'partial'`/`'failed'` on a `stage='researching'`
    event that reports a subagent's own finished `SubagentResult.status`
    (see AgentTrace/SubagentTrace's own docstrings for what each of those
    three means) -- a caller can use `state is None` to mean "started",
    matching `AgentTrace`'s own eventual (post-hoc) `SubagentTrace.status`
    for the SAME agent once the turn's `trace` machinery would otherwise
    report it.

    This is purely a live UI affordance -- it is never persisted, and it
    is safe for any consumer that doesn't recognise `type='status'` to
    silently ignore it (see contracts/internal-chat.md's own additive-
    event-type versioning rule), except services/chat's own `sse.ts`,
    which must be taught this `type` explicitly or it never reaches the
    UI at all.
    """

    type: Literal['status'] = 'status'
    stage: Literal['planning', 'researching', 'merging', 'answering']
    agent_id: str | None = None
    agent_name: str | None = None
    state: Literal['complete', 'partial', 'failed'] | None = None
    message: str


# The full discriminated union `handle_chat_stream` yields and the route
# serializes one-event-per-SSE-line -- named for exactly what it is instead
# of e.g. `ChatEvent`, since `ChatMessage` above is already a similarly-named
# but unrelated shape (one turn of `ChatRequest.history`, not a stream event).
ChatStreamEvent = (
    ChatStreamTraceEvent
    | ChatStreamDeltaEvent
    | ChatStreamSourcesEvent
    | ChatStreamDoneEvent
    | ChatStreamErrorEvent
    | ChatStreamStatusEvent
)
