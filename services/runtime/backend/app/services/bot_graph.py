"""The ONE compiled LangGraph `StateGraph` behind every chat turn
(`POST /internal/chat` and `POST /internal/chat/stream` alike) -- the
successor to chat.py's former three hand-rolled paths (direct RAG, n8n,
agent mode single/multi) and their three separate thread+queue streaming
loops. chat.py still owns every pipeline step as a plain helper function
(permissions, scope resolution, retrieval, guard, n8n client calls,
subagent research); this module only decides WHICH helper runs WHEN, as
graph nodes and edges, and where stream events are written.

Topology (`_build_graph`):

    START -> route -> {n8n_smalltalk | n8n_scope | agent_prepare | unsupported
                       | blocked | intake | overview | knowledge | conversational}
          -> trace -> {n8n_call | agent_single | agent_multi | generate}
          -> generate -> suggest -> finish -> END

Everything BEFORE `trace` is work that may still fail with a pre-stream HTTP
status (`retrieval_client.RetrievalUnavailable` from scope resolution or
retrieval, see contracts/internal-chat.md): on the streaming route
app/services/stream_bridge.py blocks until `trace` has emitted its event and
re-raises anything that arrived first, so those failures still become
404/403/503 before any `200` SSE stream exists. Everything AFTER `trace` can
only ever fail in-band (`ChatStreamErrorEvent`).

Per-turn objects that are not turn DATA (the resolved `BotConfig`, the
caller, LLM providers, the cancel Event, whether this is a streaming turn)
travel in `TurnContext` through LangGraph's run-scoped `Runtime.context`
(`StateGraph(..., context_schema=TurnContext)`); `TurnState` carries only
what the turn itself produces. The graph is compiled once at import time
(`COMPILED`), without a checkpointer -- Weave-Runtime is stateless.

`timings_ms` is never mutated in place by a node (LangGraph state updates
are merged, not shared): every node that adds a timing returns a fresh
`{**state['timings_ms'], key: value}`.

Stream events: a node writes already-complete `ChatStreamEvent`s through
`runtime.stream_writer` (LangGraph's `custom` stream mode); on the blocking
route that writer is a no-op, so the very same node code serves both
routes. `streamed=True` in the state means the answer text already went out
as `delta` events (n8n live/buffered deltas, the agent paths' final-answer
streaming) and `generate` must not emit it again.
"""

import contextvars
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.core import telemetry
from app.core.config import settings
from app.schemas.bot import BotConfig, SubagentConfig
from app.schemas.chat import (
    AgentTrace,
    ClarificationOption,
    ChatStreamDeltaEvent,
    ChatStreamDoneEvent,
    ChatStreamErrorEvent,
    ChatStreamSourcesEvent,
    ChatStreamStatusEvent,
    ChatStreamTraceEvent,
    ChatTrace,
    ChatUser,
    Clarification,
    GuardTrace,
    N8nTrace,
    RetrievalTrace,
    Source,
    Suggestions,
    TokenUsage,
)
from app.services import agent_graph as agent_graph_service
from app.services import agents as agents_service
from app.services import chat as chat_service
from app.services import llm as llm_service
from app.services import n8n_client
from app.services import router as router_service
from app.services.chat_common import _elapsed_ms
from app.services.stream_bridge import stream_error


@dataclass(frozen=True)
class TurnContext:
    """See this module's docstring. `bot` is the EFFECTIVE bot for this turn
    (central-provider override and knowledge overview already applied by
    chat.py's `prepare_turn`); `llm_provider` is None exactly for an
    n8n-provider bot; `main_llm_factory` yields a fresh instance of the
    main bot's provider for a subagent inheriting it."""

    bot: BotConfig
    user: ChatUser
    requested_collections: list[str] | None
    readable_slugs: list[str] | None
    llm_provider: llm_service.LLMProvider | None
    main_llm_factory: Callable[[], llm_service.LLMProvider]
    memory: bool
    streaming: bool
    cancel: threading.Event
    # app/services/intake.py: the bot's intake question is still unanswered
    # (asked before a knowledge answer), and the current message was a
    # rejected answer to it (asked again whatever the intent).
    intake_pending: bool = False
    intake_retry: bool = False
    # ChatRequest.continue_search: a "Weitersuchen" turn (see `_route` and
    # chat.py's `_run_knowledge_turn(clarify=...)`).
    continue_search: bool = False
    benchmark: bool = False
    # Slug -> name of the spaces this turn may search (rights scope narrowed
    # by the request's filter); empty when unknown (Retrieval outage, n8n).
    space_names: dict[str, str] = field(default_factory=dict)
    # Names of spaces in scope no LLM may see (ADR 0011); they are named when
    # the turn finds nothing.
    spaces_without_llm: tuple[str, ...] = ()
    # One section of an answer with several LLMs (app/services/space_turns.py):
    # a guard reply is left to the caller, no clarifying question is asked,
    # and its sources are numbered from `source_offset` + 1 on.
    section: bool = False
    source_offset: int = 0
    suggest: bool = True
    # The spaces among `readable_slugs` this turn's LLM may see; None = all.
    llm_spaces: frozenset[str] | None = None
    # The spaces the answer may retell from the prompt and the history, and
    # what an earlier search for the same question covered (space_turns.py).
    content_spaces: tuple[str, ...] = ()
    searched: tuple[str, ...] = ()
    # The bot's agent mode does not apply to a space with its own LLM: what
    # only an agent could answer is searched for instead.
    agent_dropped: bool = False
    bot_version: str | None = None
    # `perf_counter()` of the first answer `delta` written to the client
    # (`_write_delta`), on whichever path wrote it -- a mutable holder
    # because the n8n and multi-agent nodes write deltas long before they
    # return their state. `_finish` turns it into `ttft_ms`.
    first_delta_at: list[float] = field(default_factory=list)


class TurnState(TypedDict, total=False):
    message: str
    history: list[dict[str, str]]
    timings_ms: dict[str, float]
    total_start: float
    decision: router_service.RouterDecision
    # The router mode used for this turn: the bot's own, else ROUTER_MODE.
    router_mode: str
    branch: str
    # Direct path: the LLM-ready transcript for `generate`.
    messages: list[dict[str, str]]
    sources: list[Source]
    retrieval_trace: RetrievalTrace | None
    guard: GuardTrace | None
    clarification: Clarification | None
    # Set whenever the answer text is already decided without an LLM call
    # by `generate` (guard reply, V1-unsupported reply, n8n answer, agent
    # paths' own outcome).
    final_answer: str | None
    n8n_single_delta: bool
    n8n_trace: N8nTrace | None
    n8n_scope: list[str]
    agent_trace: AgentTrace | None
    # Single-subagent preparation (`agent_prepare`).
    subagent: SubagentConfig
    agent_scope: list[str]
    allowed_teams: list[str] | None
    subagent_llm_provider: llm_service.LLMProvider
    # Multi-subagent preparation (`agent_prepare`).
    available: list[agent_graph_service.AvailableAgent]
    subagents_by_id: dict[str, SubagentConfig]
    subagent_llm_providers: dict[str, llm_service.LLMProvider]
    # The multi_agent answer's `[source N]` facts block (agent_graph.py's
    # `GraphOutcome.answer_context`) -- that branch builds no `messages`,
    # so `suggest` grounds its follow-ups in this instead.
    answer_context: str
    # `generate`'s own LLM result on the direct path.
    answer: str
    answer_model: str | None
    streamed: bool
    errored: bool
    # `suggest`'s result for the complete trace (`_build_trace`).
    suggestions: Suggestions | None


_AGENT_BRANCHES = frozenset({'agent', 'multi_agent'})
# Branches whose trace event may name the model about to be requested --
# every other branch's answer is either already decided (no LLM call) or
# produced later by n8n/agent work the trace event cannot know about yet.
_DIRECT_BRANCHES = frozenset({'overview', 'knowledge', 'conversational'})
# Intents the intake question is asked before -- never small talk.
_INTAKE_INTENTS = frozenset({'knowledge', 'complex'})
# Branches a "Weitersuchen" turn (`TurnContext.continue_search`) re-routes
# as a knowledge question (`_route`).
_CONTINUE_SEARCH_FORCED_BRANCHES = frozenset({'conversational', 'overview', 'unsupported'})
# Branches whose sourced answer gets `ChatTrace.suggestions` (`_suggest`) --
# only when the turn holds retrieved `[source N]` passages to ground them in
# (its messages, or a multi_agent turn's `answer_context`).
_SUGGESTION_BRANCHES = frozenset({'knowledge', 'overview', 'agent', 'multi_agent'})
# How often `_suggest` checks the turn's cancel flag while it waits.
_SUGGESTIONS_POLL_SECONDS = 0.1


def _timing(state: TurnState, key: str, start: float) -> dict[str, float]:
    return {**state['timings_ms'], key: _elapsed_ms(start)}


def _write_delta(runtime: Runtime[TurnContext], text: str) -> None:
    """Every answer `delta` goes out through here, so the first one's
    time is recorded for `ttft_ms` (see `TurnContext.first_delta_at`)."""
    first = runtime.context.first_delta_at
    if not first:
        first.append(time.perf_counter())
    runtime.stream_writer(ChatStreamDeltaEvent(text=text))


# --- route ------------------------------------------------------------------


def _choose_branch(
    bot: BotConfig, decision: router_service.RouterDecision, *, intake_pending: bool = False, intake_retry: bool = False,
) -> str:
    # The topic block comes first, before any retrieval, n8n or LLM work,
    # and before the intake question (a blocked question is never asked
    # back).
    if decision.blocked_topic is not None:
        return 'blocked'
    if intake_pending and (intake_retry or decision.intent in _INTAKE_INTENTS):
        return 'intake'
    if bot.model.provider == 'n8n':
        return 'n8n_smalltalk' if decision.intent == 'conversational' else 'n8n'
    # `BotConfig`'s own `_agent_mode_is_valid` validator guarantees tool
    # support for the YAML-time model, but the central-provider override
    # (chat.py's `prepare_turn`) may have swapped `bot.model` since -- the
    # override sets its own `supports_tools`, so re-checking here is right
    # whether or not an override happened.
    agent_mode_supported = bot.model.provider == 'fake' or bool(bot.model.supports_tools)
    if (
        bot.agent is not None
        and bot.agent.enabled
        and agent_mode_supported
        and decision.intent in chat_service._AGENT_ELIGIBLE_INTENTS
    ):
        return 'multi_agent' if len(bot.agent.subagents) > 1 else 'agent'
    complex_knowledge_fallback = decision.intent == 'complex' and decision.needs_retrieval and bot.retrieval.enabled
    if decision.intent in chat_service._V1_UNSUPPORTED_INTENTS and not complex_knowledge_fallback:
        return 'unsupported'
    if decision.intent == 'overview':
        return 'overview'
    if decision.needs_retrieval and bot.retrieval.enabled:
        return 'knowledge'
    return 'conversational'


def _route(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    router_start = time.perf_counter()
    decision, router_mode, branch = choose_route(runtime.context, state['message'], state.get('decision'))
    return {
        'decision': decision,
        'router_mode': router_mode,
        'branch': branch,
        'timings_ms': _timing(state, 'router_ms', router_start),
    }


@telemetry.in_span(telemetry.ROUTE_SPAN)
def choose_route(
    ctx: TurnContext, message: str, decision: router_service.RouterDecision | None = None,
) -> tuple[router_service.RouterDecision, str, str]:
    """`(decision, router mode, branch)` for `message`. A `decision` already
    made for the same question (an earlier section of the same answer) is
    reused instead of asking the router again."""
    bot = ctx.bot
    # `llm_call` stays None without a real provider (an n8n bot) even in
    # 'llm' router mode -- router.route() then falls back to RULES with
    # `router_fallback=True`, exactly the behaviour an n8n bot needs.
    router_mode = bot.router_mode or settings.router_mode
    llm_call = (
        chat_service._router_llm_call(ctx.llm_provider)
        if router_mode == 'llm' and ctx.llm_provider is not None
        else None
    )
    if decision is None:
        decision = router_service.route(message, bot, router_mode, llm_call, memory=ctx.memory)
    branch = _choose_branch(bot, decision, intake_pending=ctx.intake_pending, intake_retry=ctx.intake_retry)
    if (
        branch in ('knowledge', 'conversational')
        and bot.retrieval.enabled
        and bot.retrieval.memory
        and router_service.asks_about_space_contents(message)
        and chat_service.named_spaces(message, ctx.space_names)
    ):
        # "Gibt es Dokumente zur Tierversicherung?": a chunk search cannot
        # tell which documents a space holds and ends in the guard, and the
        # system prompt's space list (an LLM router's 'conversational')
        # names no documents. The overview turn asks Retrieval for the named
        # space (with the memory off: its document list only) and falls
        # back to the knowledge turn when it gets nothing.
        decision = replace(decision, intent='overview', needs_retrieval=True)
        branch = 'overview'
    if ctx.agent_dropped and branch == 'unsupported' and bot.retrieval.enabled:
        decision, branch = replace(decision, intent='knowledge', needs_retrieval=True), 'knowledge'
    if ctx.continue_search and branch in _CONTINUE_SEARCH_FORCED_BRANCHES:
        # "Weitersuchen" exists to search: an open question the router would
        # answer without retrieval is routed like a knowledge question --
        # the knowledge search, or an agent bot's own agent. A bot that can
        # do neither keeps the router's branch.
        forced = replace(decision, intent='knowledge', needs_retrieval=True)
        forced_branch = _choose_branch(bot, forced, intake_pending=ctx.intake_pending, intake_retry=ctx.intake_retry)
        if forced_branch not in _CONTINUE_SEARCH_FORCED_BRANCHES:
            decision, branch = forced, forced_branch
    telemetry.set_attributes({'weave.intent': decision.intent, 'weave.branch': branch, 'weave.router_mode': router_mode})
    return decision, router_mode, branch


def _after_route(state: TurnState) -> str:
    branch = state['branch']
    if branch in _AGENT_BRANCHES:
        return 'agent_prepare'
    if branch == 'n8n':
        return 'n8n_scope'
    return branch


# --- pre-trace branches -------------------------------------------------------


def _n8n_smalltalk(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    # No n8n call, no scope resolution, no delegation token for small talk
    # -- see chat.py's `_N8N_SMALLTALK_REPLY`.
    return {'final_answer': chat_service._N8N_SMALLTALK_REPLY, 'sources': []}


@telemetry.in_span(telemetry.N8N_SCOPE_SPAN)
def _n8n_scope(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    # Runs BEFORE `trace` on purpose: `resolve_collection_scope` can raise
    # RetrievalUnavailable, which must still surface as a pre-stream 503.
    ctx = runtime.context
    if ctx.benchmark:
        raise chat_service.BenchmarkSideEffects(ctx.bot.id)
    return {'n8n_scope': chat_service.resolve_collection_scope(
        ctx.bot, ctx.user, ctx.requested_collections, readable=ctx.readable_slugs, llm_spaces=ctx.llm_spaces,
    )}


def _unsupported(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    return {'final_answer': chat_service._V1_UNSUPPORTED_REPLY, 'sources': []}


def _blocked(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    guard = runtime.context.bot.guard
    return {
        'final_answer': guard.blocked_topic_reply,
        'sources': [],
        'guard': GuardTrace(triggered=True, reason='blocked_topic', topic=state['decision'].blocked_topic),
    }


def _intake(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    # Reuses the clarify mechanism: the chat renders the options as
    # one-click replies that send the option text verbatim.
    intake = runtime.context.bot.intake
    assert intake is not None
    return {
        'final_answer': intake.question,
        'sources': [],
        'guard': GuardTrace(triggered=True, reason='intake'),
        'clarification': Clarification(
            question=intake.question,
            options=[ClarificationOption(label=option, message=option) for option in intake.options],
        ),
    }


def _base_messages(bot: BotConfig, history: list[dict[str, str]]) -> list[dict[str, str]]:
    return [{'role': 'system', 'content': bot.system_prompt}, *history]


def _knowledge_step(state: TurnState, ctx: TurnContext, messages: list[dict[str, str]], *, memory: bool) -> dict:
    """Shared by `knowledge` and an `overview` turn that found nothing in
    the memory -- chat.py's `_run_knowledge_turn` plus the guard-reply
    mapping that used to live in `_prepare_turn`."""
    bot = ctx.bot
    retrieval_start = time.perf_counter()
    result = chat_service._run_knowledge_turn(
        bot, ctx.user, state['message'], messages, ctx.requested_collections,
        history=messages[1:], llm_provider=ctx.llm_provider, readable=ctx.readable_slugs, llm_spaces=ctx.llm_spaces,
        memory=memory,
        clarify=not ctx.continue_search and not ctx.section, source_offset=ctx.source_offset,
    )
    timings = _timing(state, 'retrieval_ms', retrieval_start)
    if result.memory_ms is not None:
        timings['memory_ms'] = result.memory_ms
    if result.rewrite_ms is not None:
        timings['rewrite_ms'] = result.rewrite_ms

    if result.guard_triggered:
        # `'filter_excluded_all'` gets its OWN fixed reply, never
        # `bot.guard.no_context_reply` -- see that constant's docstring.
        if result.clarification is not None:
            guard_reply = result.clarification.question
        elif result.guard_reason == 'filter_excluded_all':
            guard_reply = chat_service._FILTER_EXCLUDED_ALL_REPLY
        else:
            guard_reply = bot.guard.no_context_reply
        return {
            'timings_ms': timings,
            'sources': [],
            'retrieval_trace': result.retrieval_trace,
            'guard': GuardTrace(triggered=True, reason=result.guard_reason),
            'final_answer': guard_reply,
            'clarification': result.clarification,
        }
    return {
        'timings_ms': timings,
        'messages': [*result.messages, {'role': 'user', 'content': state['message']}],
        'sources': result.sources,
        'retrieval_trace': result.retrieval_trace,
    }


@telemetry.in_span(telemetry.CONTEXT_BUILD_SPAN)
def _knowledge(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    ctx = runtime.context
    return _knowledge_step(state, ctx, _base_messages(ctx.bot, state['history']), memory=ctx.memory)


@telemetry.in_span(telemetry.CONTEXT_BUILD_SPAN)
def _overview(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """ADR-0009: an overview question is answered from the knowledge memory
    first; with nothing there it continues as a regular knowledge turn, or
    as a plain conversational turn when the bot's own overview block (already
    in the system prompt) answers it -- never a chunk search that ends in
    the guard ("never worse than today")."""
    ctx = runtime.context
    bot = ctx.bot
    decision = state['decision']
    messages = _base_messages(bot, state['history'])
    timings = state['timings_ms']
    overview = None
    if bot.retrieval.enabled:
        memory_start = time.perf_counter()
        overview = chat_service._run_overview_turn(
            bot, ctx.user, state['message'], messages, ctx.requested_collections, ctx.readable_slugs,
            llm_spaces=ctx.llm_spaces, listing_only=not ctx.memory, source_offset=ctx.source_offset,
        )
        timings = _timing(state, 'memory_ms', memory_start)
    if overview is not None:
        messages, sources, retrieval_trace = overview
        return {
            'timings_ms': timings,
            'messages': [*messages, {'role': 'user', 'content': state['message']}],
            'sources': sources,
            'retrieval_trace': retrieval_trace,
        }
    if router_service.answered_from_bot_overview(state['message']):
        return {
            'timings_ms': timings,
            'decision': replace(decision, intent='conversational', needs_retrieval=False),
            'messages': [*messages, {'role': 'user', 'content': state['message']}],
            'sources': [],
        }
    if decision.needs_retrieval and bot.retrieval.enabled:
        # The memory was already asked for this question -- no second
        # orientation call.
        return {**_knowledge_step({**state, 'timings_ms': timings}, ctx, messages, memory=False)}
    return {
        'timings_ms': timings,
        'messages': [*messages, {'role': 'user', 'content': state['message']}],
        'sources': [],
    }


@telemetry.in_span(telemetry.CONTEXT_BUILD_SPAN)
def _conversational(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    ctx = runtime.context
    return {
        'messages': [*_base_messages(ctx.bot, state['history']), {'role': 'user', 'content': state['message']}],
        'sources': [],
    }


@telemetry.in_span(telemetry.AGENT_PREPARE_SPAN)
def _agent_prepare(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """Collections-scope resolution for the agent paths (can raise
    RetrievalUnavailable -> must run before `trace`) plus per-subagent LLM
    provider resolution. Provider order is an observable contract (tests
    script `get_llm` by call order): the main bot's provider was already
    created by `prepare_turn`; subagents follow here, in YAML order."""
    ctx = runtime.context
    bot = ctx.bot
    assert ctx.llm_provider is not None  # never an n8n bot here
    allowed_teams = chat_service._allowed_teams(bot, ctx.user)

    if state['branch'] == 'multi_agent':
        available = chat_service._available_agents_for_graph(
            bot, ctx.user, ctx.requested_collections, allowed_teams, user_readable=ctx.readable_slugs,
            llm_spaces=ctx.llm_spaces,
        )
        available_ids = {agent['agent_id'] for agent in available}
        resolved = {
            subagent.id: chat_service._subagent_endpoint_llm(subagent, bot)
            for subagent in bot.agent.subagents
            if subagent.id in available_ids
        }
        # Every subagent gets its OWN provider instance, even one inheriting
        # the main model: research workers run concurrently and must never
        # share one mutable FakeLLM queue/connection pool.
        providers = {
            subagent_id: (
                endpoint_llm
                or (llm_service.get_llm(subagent.model.provider) if subagent.model is not None else ctx.main_llm_factory())
            )
            for subagent_id, (subagent, endpoint_llm) in resolved.items()
        }
        return {
            'available': available,
            'subagents_by_id': {subagent_id: subagent for subagent_id, (subagent, _) in resolved.items()},
            'subagent_llm_providers': providers,
            'allowed_teams': allowed_teams,
        }

    subagent, endpoint_llm = chat_service._subagent_endpoint_llm(
        chat_service._select_subagent(bot, ctx.user, ctx.readable_slugs, ctx.llm_spaces), bot,
    )
    agent_scope = chat_service._resolve_agent_scope(
        bot, subagent, ctx.user, ctx.requested_collections, user_readable=ctx.readable_slugs, llm_spaces=ctx.llm_spaces,
    )
    subagent_model = subagent.model
    subagent_llm_provider = endpoint_llm or (
        ctx.llm_provider
        if subagent_model is None or subagent_model.provider == bot.model.provider
        else llm_service.get_llm(subagent_model.provider)
    )
    return {
        'subagent': subagent,
        'agent_scope': agent_scope,
        'allowed_teams': allowed_teams,
        'subagent_llm_provider': subagent_llm_provider,
    }


# --- trace --------------------------------------------------------------------


_GUARD_OUTCOMES = {
    'clarify': 'clarify',
    'intake': 'clarify',
    'no_context': 'no_context',
    'no_collections': 'no_context',
    'blocked_topic': 'refused',
    'filter_excluded_all': 'other',
}
_FIXED_REPLY_BRANCHES = frozenset({'unsupported', 'n8n_smalltalk'})
_NUMBERED_SOURCE_BRANCHES = frozenset({'knowledge', 'overview'})


def turn_outcome(state: TurnState) -> str:
    guard = state.get('guard')
    if guard is not None and guard.triggered:
        return _GUARD_OUTCOMES.get(guard.reason or '', 'other')
    if state.get('branch') in _FIXED_REPLY_BRANCHES:
        return 'other'
    return 'answered'


def _with_cited_hits(retrieval: RetrievalTrace, sources: list[Source]) -> RetrievalTrace:
    cited = {(source.document_id, source.chunk_id) for source in sources if not source.uncited}
    return retrieval.model_copy(update={'hits': [
        hit.model_copy(update={'cited': (hit.document_id, hit.chunk_id) in cited}) for hit in retrieval.hits
    ]})


def _build_trace(state: TurnState, ctx: TurnContext, *, model: str | None) -> ChatTrace:
    decision = state['decision']
    retrieval = state.get('retrieval_trace')
    content_spaces = [*ctx.content_spaces, *(retrieval.collections if retrieval else state.get('n8n_scope') or [])]
    if retrieval is not None and ctx.searched:
        retrieval = retrieval.model_copy(update={
            'collections': list(dict.fromkeys([*retrieval.collections, *ctx.searched])),
        })
    if retrieval is not None and retrieval.hits and state.get('branch') in _NUMBERED_SOURCE_BRANCHES:
        retrieval = _with_cited_hits(retrieval, state.get('sources') or [])
    return ChatTrace(
        intent=decision.intent,
        confidence=decision.confidence,
        needs_retrieval=decision.needs_retrieval,
        needs_tool=decision.needs_tool,
        retrieval=retrieval,
        clarification=state.get('clarification'),
        suggestions=state.get('suggestions'),
        model=model,
        router_mode=state.get('router_mode') or settings.router_mode,
        timings_ms=state['timings_ms'],
        guard=state.get('guard'),
        n8n=state.get('n8n_trace'),
        agent=state.get('agent_trace'),
        spaces_without_llm=list(ctx.spaces_without_llm),
        content_spaces=list(dict.fromkeys(content_spaces)),
        outcome=turn_outcome(state),
        usage=token_usage(llm_service.current_turn_usage()),
        bot_version=ctx.bot_version,
    )


def token_usage(usage: llm_service.TurnUsage | None) -> TokenUsage | None:
    totals = usage.totals() if usage is not None else None
    if totals is None:
        return None
    return TokenUsage(input_tokens=totals.prompt_tokens, output_tokens=totals.completion_tokens)


def _trace(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """Emits the stream's first event. `model` is the model ABOUT to be
    requested on the direct path and None whenever no LLM call will happen
    (answer already decided) or the answer comes from work the trace event
    cannot know about yet (n8n flow, agent research)."""
    if runtime.context.streaming:
        model = (
            runtime.context.bot.model.model
            if state.get('final_answer') is None and state['branch'] in _DIRECT_BRANCHES
            else None
        )
        opening = _build_trace(state, runtime.context, model=model).model_copy(
            update={'outcome': None, 'usage': None},
        )
        if opening.retrieval is not None and opening.retrieval.hits:
            # The hit list goes out once, with the closing trace (`_finish`).
            opening = opening.model_copy(update={'retrieval': opening.retrieval.model_copy(update={'hits': []})})
        runtime.stream_writer(ChatStreamTraceEvent(trace=opening))
    return {}


def _after_trace(state: TurnState) -> str:
    branch = state['branch']
    if branch == 'n8n':
        return 'n8n_call'
    if branch == 'agent':
        return 'agent_single'
    if branch == 'multi_agent':
        return 'agent_multi'
    return 'generate'


# --- post-trace work ------------------------------------------------------------


@telemetry.in_span(telemetry.N8N_FLOW_SPAN)
def _n8n_call(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    ctx = runtime.context
    bot = ctx.bot
    scope = state['n8n_scope']
    llm_service.mark_turn_usage_unreported()
    if not ctx.streaming:
        n8n_start = time.perf_counter()
        result = chat_service._run_n8n_flow_blocking(bot, state['message'], state['history'], ctx.user, scope)
        timings = _timing(state, 'n8n_ms', n8n_start)
        kept_sources, dropped_count = chat_service._filter_n8n_sources_by_scope(result.sources, scope, bot_id=bot.id)
        n8n_trace = N8nTrace(dropped_sources=dropped_count)
        if bot.guard.require_sources and not kept_sources:
            return {
                'timings_ms': timings, 'sources': [], 'guard': GuardTrace(triggered=True, reason='no_context'),
                'final_answer': bot.guard.no_context_reply, 'n8n_single_delta': False, 'n8n_trace': n8n_trace,
            }
        return {
            'timings_ms': timings, 'sources': kept_sources, 'final_answer': result.answer,
            'n8n_single_delta': True, 'n8n_trace': n8n_trace,
        }

    # Streaming: `bot.guard.require_sources` BUFFERS every delta until the
    # flow reported its sources, THEN filters by scope and applies the guard
    # (a triggered guard discards the buffered text for the fixed reply;
    # otherwise the whole answer goes out as ONE delta). Without
    # `require_sources` every delta is forwarded the instant it arrives.
    writer = runtime.stream_writer
    require_sources = bot.guard.require_sources
    buffered: list[str] = []
    sources: list[Source] = []
    error_detail: str | None = None
    error_code = 'llm_failed'
    n8n_start = time.perf_counter()
    try:
        if bot.n8n.streaming:
            for stream_event in n8n_client.run_flow_stream(
                bot, state['message'], state['history'], ctx.user, scope, cancel=ctx.cancel,
            ):
                if isinstance(stream_event, n8n_client.N8nStreamDelta):
                    if stream_event.text:
                        if require_sources:
                            buffered.append(stream_event.text)
                        else:
                            _write_delta(runtime, stream_event.text)
                elif isinstance(stream_event, n8n_client.N8nStreamSources):
                    sources = stream_event.sources
                elif isinstance(stream_event, n8n_client.N8nStreamError):
                    # Authored by the flow itself (like its answer text), so
                    # it may be shown -- capped, and never empty.
                    error_detail = (stream_event.detail or '').strip()[:500] or 'Der n8n-Agentenflow hat einen Fehler gemeldet.'
                    break
                elif isinstance(stream_event, n8n_client.N8nStreamDone):
                    break
                if ctx.cancel.is_set():
                    break
        else:
            result = n8n_client.run_flow(bot, state['message'], state['history'], ctx.user, scope)
            if result.answer:
                if require_sources:
                    buffered.append(result.answer)
                else:
                    _write_delta(runtime, result.answer)
            sources = result.sources
    except Exception as exc:  # noqa: BLE001 -- 200/text-event-stream is already committed; in-band error only
        # The exception text names the webhook_url and may quote raw n8n
        # response fragments -- fine for the server log, never for a browser.
        chat_service.logger.warning('n8n stream turn failed for bot %s: %s', bot.id, exc)
        error_code = stream_error(exc)['code']
        if isinstance(exc, n8n_client.N8nUnavailable):
            error_detail = 'Der n8n-Agentenflow ist derzeit nicht erreichbar oder hat nicht rechtzeitig geantwortet.'
        elif isinstance(exc, n8n_client.N8nError):
            error_detail = 'Der n8n-Agentenflow hat eine ungültige Antwort geliefert.'
        else:
            error_detail = 'Der n8n-Agentenflow ist unerwartet fehlgeschlagen.'

    timings = _timing(state, 'n8n_ms', n8n_start)
    if error_detail is not None:
        writer(ChatStreamErrorEvent(detail=error_detail, code=error_code, stage='generation'))
        return {'errored': True, 'streamed': True, 'timings_ms': timings}

    kept_sources, dropped_count = chat_service._filter_n8n_sources_by_scope(sources, scope, bot_id=bot.id)
    if require_sources and not kept_sources:
        reply = chat_service.guard_reply(bot.guard.no_context_reply, 'no_context', ctx.spaces_without_llm)
        for delta in llm_service.iter_text_deltas(reply):
            _write_delta(runtime, delta)
        return {
            'sources': [], 'streamed': True, 'guard': GuardTrace(triggered=True, reason='no_context'),
            'n8n_trace': N8nTrace(dropped_sources=dropped_count), 'timings_ms': timings,
        }
    if require_sources:
        full_text = ''.join(buffered)
        if full_text:
            _write_delta(runtime, full_text)
    return {
        'sources': kept_sources, 'streamed': True, 'n8n_trace': N8nTrace(dropped_sources=dropped_count),
        'timings_ms': timings,
    }


@telemetry.in_span(telemetry.AGENT_SINGLE_SPAN)
def _agent_single(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """ONE subagent's bounded `search_knowledge`
    loop, then the guard on its hits, then the main bot's final answer from
    the structured facts (`generate`, via `messages`). Kept as its own node
    rather than a one-entry fan-out through the multi-subagent graph: its
    status events, prompt and budget semantics are an observable contract
    and differ from the graph's (no planning/merging stages, no turn-wide
    search budget, `_facts_context_block` prompt)."""
    ctx = runtime.context
    bot = ctx.bot
    writer = runtime.stream_writer
    subagent = state['subagent']
    writer(ChatStreamStatusEvent(
        stage='researching', agent_id=subagent.id, agent_name=subagent.name, message=f'{subagent.name} wird durchsucht',
    ))
    agent_start = time.perf_counter()
    subagent_model = subagent.model or bot.model
    result = agents_service.run_subagent(
        bot, subagent, state['message'], state['agent_scope'], state['subagent_llm_provider'],
        model=subagent_model.model, temperature=subagent_model.temperature, allowed_teams=state['allowed_teams'],
        cancel=ctx.cancel, memory=ctx.memory,
    )
    timings = _timing(state, 'agent_ms', agent_start)
    writer(ChatStreamStatusEvent(
        stage='researching', agent_id=subagent.id, agent_name=subagent.name, state=result.status,
        message=f'{subagent.name} abgeschlossen',
    ))
    sources = chat_service._sources_from_result(result)
    agent_trace = chat_service._agent_trace_for(bot, result, subagent)
    retrieval_trace = chat_service.agent_retrieval_trace(bot, [result])

    if bot.guard.require_sources and not sources:
        return {
            'timings_ms': timings, 'sources': [], 'guard': GuardTrace(triggered=True, reason='no_context'),
            'final_answer': bot.guard.no_context_reply, 'agent_trace': agent_trace,
            'retrieval_trace': retrieval_trace,
        }

    writer(ChatStreamStatusEvent(stage='answering', message='Antwort wird formuliert'))
    messages = [
        {'role': 'system', 'content': bot.system_prompt},
        *state['history'],
        {'role': 'system', 'content': chat_service._facts_context_block(subagent, result)},
        {'role': 'user', 'content': state['message']},
    ]
    return {
        'timings_ms': timings, 'sources': sources, 'messages': messages, 'agent_trace': agent_trace,
        'retrieval_trace': retrieval_trace,
    }


@telemetry.in_span(telemetry.AGENT_GRAPH_SPAN)
def _agent_multi(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """The LangGraph orchestrator-worker flow
    (app/services/agent_graph.py) as a nested graph. Its `answer` node
    streams the final answer itself (via `progress_cb`), so `streamed=True`
    unless the guard fired -- then `final_answer` is the fixed reply for
    `generate` to chunk out, exactly like every other guard outcome."""
    ctx = runtime.context
    bot = ctx.bot
    assert ctx.llm_provider is not None
    writer = runtime.stream_writer

    def _progress_cb(kind: str, payload: Any) -> None:
        if kind == 'status':
            writer(payload)
        elif kind == 'delta':
            _write_delta(runtime, payload)

    agent_start = time.perf_counter()
    outcome = agent_graph_service.run_graph(
        bot, state['message'], state['history'], state['available'], state['subagents_by_id'],
        state['subagent_llm_providers'], ctx.llm_provider,
        cancel=ctx.cancel, progress_cb=_progress_cb if ctx.streaming else None, memory=ctx.memory,
    )
    timings = _timing(state, 'agent_ms', agent_start)
    return {
        'timings_ms': timings,
        'sources': outcome.sources,
        'guard': GuardTrace(triggered=True, reason='no_context') if outcome.guard_triggered else None,
        'final_answer': outcome.final_answer,
        'agent_trace': outcome.agent_trace,
        'retrieval_trace': chat_service.agent_retrieval_trace(bot, outcome.results),
        # The model the graph's own `answer` node reported (`None` when
        # the guard answered instead).
        'answer_model': outcome.answer_model,
        # Kept for `suggest`: this branch has no `messages` to ground in.
        'answer_context': outcome.answer_context,
        # A non-guard outcome's full answer already went out as deltas.
        'streamed': ctx.streaming and not outcome.guard_triggered,
    }


def _cited(state: TurnState, answer: str, offset: int = 0) -> dict:
    """A knowledge/overview turn numbered its sources for the LLM (chat.py's
    `_context_block`/`_memory_sources`): report only the ones the answer
    cites. Agent turns number facts, not sources, and keep theirs as is."""
    if state['branch'] not in ('knowledge', 'overview') or not state.get('sources'):
        return {}
    return {'sources': chat_service.cited_sources(answer, state['sources'], offset)}


def _generate(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    ctx = runtime.context
    bot = ctx.bot
    writer = runtime.stream_writer
    if state.get('streamed'):
        return {}

    final_answer = state.get('final_answer')
    guard = state.get('guard')
    if final_answer is not None and guard is not None and guard.triggered:
        if ctx.section:
            # Nothing found for this section: app/services/space_turns.py
            # leaves it out, or answers once for all of them.
            return {'streamed': True}
        final_answer = chat_service.guard_reply(final_answer, guard.reason, ctx.spaces_without_llm)
    if final_answer is not None:
        if ctx.streaming:
            if state.get('n8n_single_delta'):
                # A finished n8n reply has no smaller meaningful unit --
                # exactly ONE delta (none for an empty answer).
                deltas = iter([final_answer] if final_answer else [])
            else:
                deltas = llm_service.iter_text_deltas(final_answer)
            for delta in deltas:
                _write_delta(runtime, delta)
        return {'streamed': True, 'final_answer': final_answer}

    if ctx.streaming and ctx.cancel.is_set():
        return {'errored': True, 'streamed': True}
    messages = state['messages']
    assert ctx.llm_provider is not None  # never an n8n bot on this path
    llm_start = time.perf_counter()
    if ctx.streaming:
        parts: list[str] = []
        streamed = llm_service.LLMStreamResult()
        try:
            with telemetry.generation(bot.model.provider, bot.model.model) as generation:
                for delta in llm_service.iter_chat_stream(
                    ctx.llm_provider, messages, model=bot.model.model, temperature=bot.model.temperature,
                    cancel=ctx.cancel, result=streamed,
                ):
                    parts.append(delta)
                    _write_delta(runtime, delta)
                telemetry.record_generation(
                    generation,
                    response_model=streamed.model,
                    input_tokens=streamed.usage.prompt_tokens if streamed.usage else None,
                    output_tokens=streamed.usage.completion_tokens if streamed.usage else None,
                )
        except llm_service.LLMError as exc:
            if state['branch'] in _AGENT_BRANCHES:
                # The agent paths report any failure with their own fixed
                # text (see stream_bridge.py) -- never the provider's own.
                raise
            # The LLMError text names the
            # internal endpoint URL and may quote the upstream body -- fine
            # for the server log, never for a browser.
            chat_service.logger.warning('LLM stream turn failed for bot %s: %s', bot.id, exc)
            if exc.transient:
                detail = 'Das Sprachmodell ist derzeit nicht erreichbar. Bitte versuche es später erneut.'
            else:
                detail = 'Das Sprachmodell hat die Anfrage nicht beantwortet.'
            writer(ChatStreamErrorEvent(detail=detail, **stream_error(exc)))
            return {'errored': True, 'streamed': True}
        if ctx.cancel.is_set():
            # The client is gone and the LLM stream was closed early: no
            # closing trace/sources/done, no follow-up suggestions.
            return {'errored': True, 'streamed': True}
        answer = ''.join(parts)
        return {
            'timings_ms': _timing(state, 'llm_ms', llm_start), 'streamed': True,
            # Reported on the stream's closing `trace` event (`_finish`).
            'answer_model': bot.model.model,
            # Kept for `suggest`; the client already has it as deltas.
            'answer': answer,
            **_cited(state, answer, ctx.source_offset),
        }

    with telemetry.generation(bot.model.provider, bot.model.model) as generation:
        llm_result = llm_service.counted_chat(
            ctx.llm_provider, messages, model=bot.model.model, temperature=bot.model.temperature,
        )
        telemetry.record_generation(
            generation,
            response_model=llm_result.model,
            input_tokens=llm_result.usage.prompt_tokens if llm_result.usage else None,
            output_tokens=llm_result.usage.completion_tokens if llm_result.usage else None,
        )
    return {
        **_cited(state, llm_result.content, ctx.source_offset),
        'timings_ms': _timing(state, 'llm_ms', llm_start),
        'answer': llm_result.content,
        'answer_model': llm_result.model,
    }


def _suggest(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    """One extra LLM call after a sourced, unguarded answer of a knowledge,
    overview or agent turn: follow-up questions grounded in the turn's
    retrieved passages (chat.py's `_suggestions`). Runs after the last
    delta and before the closing trace, which carries the result. Never
    for n8n bots, guard outcomes, failed or cancelled turns, or turns
    without retrieved passages."""
    ctx = runtime.context
    guard = state.get('guard')
    messages = list(state.get('messages') or [])
    if state.get('answer_context'):
        messages.append({'role': 'system', 'content': state['answer_context']})
    passages = chat_service.suggestion_passages(messages)
    if (
        not passages
        or not ctx.suggest
        or state.get('errored')
        or ctx.cancel.is_set()
        or state['branch'] not in _SUGGESTION_BRANCHES
        or (guard is not None and guard.triggered)
        or not state.get('sources')
        or not chat_service.suggestions_enabled(ctx.bot)
        # An answer that cites none of its numbered sources did not use
        # them (e.g. it listed the spaces from the system prompt): follow-
        # ups built from those unrelated sources only lead astray.
        or all(source.uncited for source in state['sources'])
    ):
        return {}
    answer = state.get('answer') or state.get('final_answer') or ''
    suggest_start = time.perf_counter()
    # On a worker thread, so a slow or retrying provider cannot hold back
    # `done` (and with it Weave-API's save of the answer the user already
    # read) past the deadline or a cancelled turn. A call still running
    # then finishes in the background and its result is dropped. The
    # turn's context goes along (answer_eval counts LLM calls through it).
    result: list = []
    turn_context = contextvars.copy_context()
    worker = threading.Thread(
        target=lambda: result.append(turn_context.run(
            chat_service._suggestions, ctx.bot, state['message'], answer, state['sources'], ctx.llm_provider,
            passages,
        )),
        name='weave-suggestions',
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + settings.chat_suggestions_timeout_seconds
    while worker.is_alive() and not ctx.cancel.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            chat_service.logger.warning(
                'suggestions for bot %s dropped after %.1fs', ctx.bot.id, settings.chat_suggestions_timeout_seconds,
            )
            break
        worker.join(min(remaining, _SUGGESTIONS_POLL_SECONDS))
    suggestions = result[0] if result else None
    return {'suggestions': suggestions, 'timings_ms': _timing(state, 'suggest_ms', suggest_start)}


def _with_notices(bot, sources: list[Source]) -> list[Source]:
    """Each source from a knowledge space the bot flags
    (`bot.collection_notices`) carries that space's notice."""
    notices = {notice.collection: notice.text for notice in bot.collection_notices}
    if not notices:
        return sources
    return [
        source.model_copy(update={'notice': notices[source.collection]}) if source.collection in notices else source
        for source in sources
    ]


def _finish(state: TurnState, runtime: Runtime[TurnContext]) -> dict:
    first_delta_at = runtime.context.first_delta_at
    if runtime.context.streaming and first_delta_at:
        # Time to the first answer token the client saw, measured like
        # `total_ms` from the start of `_prepare_context`; absent on the
        # blocking route and when no delta went out.
        state = {**state, 'timings_ms': {
            **state['timings_ms'], 'ttft_ms': (first_delta_at[0] - state['total_start']) * 1000,
        }}
    timings = _timing(state, 'total_ms', state['total_start'])
    sources = _with_notices(runtime.context.bot, state.get('sources') or [])
    if runtime.context.streaming and not state.get('errored'):
        # The opening `trace` event (`_trace`) goes out before any answer
        # work: an agent turn's searches, the answering model and
        # llm_ms/total_ms are not known yet. This closing one carries the
        # complete trace, the same `ChatTrace` the blocking route returns;
        # a consumer keeps the last `trace` it saw.
        final_trace = _build_trace(
            {**state, 'timings_ms': timings}, runtime.context, model=state.get('answer_model'),
        )
        runtime.stream_writer(ChatStreamTraceEvent(trace=final_trace))
        runtime.stream_writer(ChatStreamSourcesEvent(sources=sources))
        runtime.stream_writer(ChatStreamDoneEvent())
    return {'timings_ms': timings, 'sources': sources}


# --- graph ----------------------------------------------------------------------

_PRE_TRACE_NODES = (
    'n8n_smalltalk', 'n8n_scope', 'agent_prepare', 'unsupported', 'blocked', 'intake', 'overview', 'knowledge',
    'conversational',
)
_POST_TRACE_NODES = ('n8n_call', 'agent_single', 'agent_multi', 'generate')


def _build_graph():
    graph = StateGraph(TurnState, context_schema=TurnContext)
    graph.add_node('route', _route)
    graph.add_node('n8n_smalltalk', _n8n_smalltalk)
    graph.add_node('n8n_scope', _n8n_scope)
    graph.add_node('agent_prepare', _agent_prepare)
    graph.add_node('unsupported', _unsupported)
    graph.add_node('blocked', _blocked)
    graph.add_node('intake', _intake)
    graph.add_node('overview', _overview)
    graph.add_node('knowledge', _knowledge)
    graph.add_node('conversational', _conversational)
    graph.add_node('trace', _trace)
    graph.add_node('n8n_call', _n8n_call)
    graph.add_node('agent_single', _agent_single)
    graph.add_node('agent_multi', _agent_multi)
    graph.add_node('generate', _generate)
    graph.add_node('suggest', _suggest)
    graph.add_node('finish', _finish)

    graph.add_edge(START, 'route')
    graph.add_conditional_edges('route', _after_route, list(_PRE_TRACE_NODES))
    for node in _PRE_TRACE_NODES:
        graph.add_edge(node, 'trace')
    graph.add_conditional_edges('trace', _after_trace, list(_POST_TRACE_NODES))
    for node in ('n8n_call', 'agent_single', 'agent_multi'):
        graph.add_edge(node, 'generate')
    graph.add_edge('generate', 'suggest')
    graph.add_edge('suggest', 'finish')
    graph.add_edge('finish', END)
    return graph.compile()


COMPILED = _build_graph()


def initial_state(
    message: str, history: list[dict[str, str]], total_start: float, timings: dict[str, float] | None = None,
) -> TurnState:
    """`timings` seeds `timings_ms` with what was measured before the graph
    runs (`prepare_context_ms`, chat.py's `_prepare_context`)."""
    return {'message': message, 'history': history, 'timings_ms': dict(timings or {}), 'total_start': total_start}


def run_config() -> RunnableConfig:
    """The turn graph runs its nodes strictly one at a time, so it needs no
    `max_concurrency` of its own -- and must NOT set one: LangGraph sizes
    the run's worker pool from it, and the streaming run keeps one worker
    busy waiting for stream events, so `max_concurrency=1` would starve
    every node. The research fan-out's own bound (`agent.limits.max_parallel`)
    is applied by agent_graph.run_graph on its nested run."""
    return RunnableConfig()
