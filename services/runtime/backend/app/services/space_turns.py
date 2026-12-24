"""One answer, one LLM per knowledge space (ADR 0011).

A knowledge space may have its own LLM; the others share the bot's (global)
one once an admin approved it. `plan` turns a question into the scopes it
needs, each for exactly one LLM. Almost always that is one, and the turn runs
as before. When the question finds something in spaces with different LLMs,
every one of them writes its own section from its own spaces only: its own
search, context, glossary and history. Nothing is merged by a further LLM,
because that one would see content it has no access to.
"""

import contextvars
import logging
import queue
import re
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import closing
from dataclasses import replace

from app.core.config import settings
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ChatStreamDeltaEvent,
    ChatStreamDoneEvent,
    ChatStreamErrorEvent,
    ChatStreamEvent,
    ChatStreamSourcesEvent,
    ChatStreamTraceEvent,
    ChatTrace,
    RetrievalTrace,
    SectionTrace,
    Source,
)
from app.services import bot_graph, retrieval_client
from app.services import router as router_service
from app.services import chat as chat_service
from app.services import llm as llm_service
from app.services.botconfig import load_bot
from app.services.chat import NO_COLLECTION_SENTINEL, TurnScope
from app.services.chat_common import KEEPALIVE, Keepalive, _elapsed_ms
from app.services.chat_config_client import ChatConfigUnavailable, SpaceLlmAccess
from app.services.stream_bridge import stream_error

logger = logging.getLogger(__name__)

# Each section is at least one LLM call.
MAX_SECTIONS = 5
_TITLE_SPACES = 3
_SEARCH_BRANCHES = frozenset({'knowledge', 'agent', 'multi_agent'})
# German, user-facing like chat.py's fixed replies.
_SECTION_FAILED = 'Für diesen Bereich konnte keine Antwort erzeugt werden.'
_LEFT_OUT = (
    'Nicht berücksichtigt, weil eine Antwort höchstens {limit} Abschnitte hat: {names}. '
    'Frage nach diesen Bereichen einzeln.'
)
_ALL_FAILED = 'Das Sprachmodell ist derzeit nicht erreichbar. Bitte versuche es später erneut.'
# What ends one section, never the others.
_SECTION_ERRORS = (
    llm_service.LLMError, retrieval_client.RetrievalUnavailable, retrieval_client.RetrievalError, ChatConfigUnavailable,
)


def plan(request: ChatRequest) -> list[TurnScope]:
    """The scopes this question needs, the shared one first. Raises what the
    turn itself would raise before its first event (bot lookup, permissions,
    Retrieval or the control plane unavailable)."""
    bot = chat_service.bot_for_caller(load_bot(request.bot_id), request.user)
    if bot.model.provider == 'n8n':
        return [_n8n_scope(request)]
    if not bot.retrieval.enabled:
        # It never searches, so an answer of unknown origin holds no content.
        return [_history_scope(request, unknown=True)]
    try:
        readable = chat_service._readable_collections(request.user)
    except (retrieval_client.RetrievalUnavailable, retrieval_client.RetrievalError) as exc:
        # A conversational turn does not need Retrieval; a knowledge turn
        # asks again and reports the outage.
        logger.warning('knowledge spaces not available for bot %s: %s', bot.id, exc)
        return [_history_scope(request, unknown=False)]
    access = _access(request, readable)
    if access is None:
        return [TurnScope(readable=readable)]

    by_slug = {space.slug: space for space in readable}
    in_scope = chat_service.resolve_collection_scope(bot, request.user, request.collections, readable=list(by_slug))
    own = [slug for slug in in_scope if slug in by_slug and access.mode(slug) == 'own']
    shared = replace(
        _shared_scope(access, readable, in_scope),
        named_only=tuple(replace(by_slug[slug], description=None) for slug in own),
    )

    def own_scope(slug: str) -> TurnScope:
        return TurnScope(
            readable=[by_slug[slug]], own=access.spaces[slug], knowledge_memory_mode=access.knowledge_memory_mode,
            history_spaces=frozenset({slug}), spaces_without_llm=shared.spaces_without_llm, title=by_slug[slug].name,
        )

    if not own:
        return [shared]
    shared_slugs = [slug for slug in in_scope if slug == NO_COLLECTION_SENTINEL or access.mode(slug) == 'global']
    if not shared_slugs and len(own) == 1:
        return [own_scope(own[0])]

    # Spaces with different LLMs: route once, then let a search decide which
    # of them have something to say.
    shared_available = True
    try:
        context, state = chat_service._prepare_context(request, streaming=False, scope=shared)
    except ChatConfigUnavailable as exc:
        # Without the global LLM the others still answer: routed by rules,
        # searched as asked.
        logger.warning('global LLM not available for bot %s: %s', bot.id, exc)
        shared_available = False
        context, state = chat_service._prepare_context(request, streaming=False, scope=own_scope(own[0]))
        context = replace(context, llm_provider=None)
    names = {slug: by_slug[slug].name for slug in in_scope if slug in by_slug}
    with_llm = {slug: name for slug, name in names.items() if access.mode(slug) != 'none'}
    decision, _, branch = bot_graph.choose_route(replace(context, space_names=with_llm), state['message'])
    searched: tuple[str, ...] = ()
    message = state['message']
    named = chat_service.named_spaces(message, names) if branch == 'overview' else []
    lists_spaces = branch == 'overview' and router_service.answered_from_bot_overview(message)
    if named:
        found = [slug for slug in named if slug in with_llm]
    elif lists_spaces and router_service.asks_about_space_contents(message):
        # "Welche Dokumente gibt es?": every space answers for itself.
        found = [slug for slug in (*shared_slugs, *own) if slug in with_llm]
    elif lists_spaces:
        # "Was weißt du?": the list of spaces in the shared prompt answers it.
        found = []
    elif branch == 'overview' or branch in _SEARCH_BRANCHES:
        searched = (*shared_slugs, *own)
        found = _spaces_with_hits(request, context, state, list(searched))
    elif shared_available:
        return [replace(shared, decision=decision)]
    else:
        found = []
    shared = replace(shared, decision=decision, searched=searched)

    def own_section(slug: str) -> TurnScope:
        return replace(own_scope(slug), decision=decision, searched=searched)

    shared_found = [slug for slug in found if slug in shared_slugs]
    own_found = [slug for slug in found if slug not in shared_slugs]
    if not own_found:
        use_shared = shared_found or (shared_available and (shared_slugs or lists_spaces))
        return [shared] if use_shared else [own_section(own[0])]
    if not shared_found and len(own_found) == 1:
        return [own_section(own_found[0])]
    scopes = [own_section(slug) for slug in own_found]
    if shared_found:
        titles = [by_slug[slug].name for slug in shared_found if slug in by_slug][:_TITLE_SPACES]
        scopes.insert(0, replace(shared, title=', '.join(titles) or 'Dokumente ohne Wissensbereich'))
    left_out = tuple(scope.title for scope in scopes[MAX_SECTIONS:])
    scopes = scopes[:MAX_SECTIONS]
    return [
        replace(scope, section=True, suggest=scope is scopes[-1], left_out=left_out) for scope in scopes
    ]


def _access(request: ChatRequest, readable: list[retrieval_client.Collection]) -> SpaceLlmAccess | None:
    """The LLM access of the readable spaces and of those earlier answers rest
    on, which the person may no longer read."""
    earlier = [slug for turn in request.history if turn.role == 'assistant' for slug in turn.collections or []]
    slugs = dict.fromkeys([*(space.slug for space in readable), *earlier])
    slugs.pop(NO_COLLECTION_SENTINEL, None)
    return chat_service.fetch_space_llm(list(slugs))


def _history_spaces(access: SpaceLlmAccess) -> frozenset[str]:
    return frozenset([*(slug for slug in access.spaces if access.mode(slug) == 'global'), NO_COLLECTION_SENTINEL])


def _history_scope(request: ChatRequest, *, unknown: bool) -> TurnScope:
    """For a run without a space list: only the history may hold content."""
    access = _access(request, [])
    return TurnScope() if access is None else TurnScope(history_spaces=_history_spaces(access), unknown_history=unknown)


def _shared_scope(
    access: SpaceLlmAccess, readable: list[retrieval_client.Collection], in_scope: list[str],
) -> TurnScope:
    """What the bot's own (global) LLM may see."""
    approved = [space for space in readable if access.mode(space.slug) == 'global']
    names = {space.slug: space.name for space in readable}
    return TurnScope(
        readable=approved, rights=tuple(names), knowledge_memory_mode=access.knowledge_memory_mode,
        history_spaces=_history_spaces(access), unknown_history=len(approved) == len(readable),
        spaces_without_llm=tuple(names[slug] for slug in in_scope if slug in names and access.mode(slug) == 'none'),
    )


def _n8n_scope(request: ChatRequest) -> TurnScope:
    """An external flow picks its LLM itself: it gets the approved spaces and
    the history resting on them. Small talk never reaches the flow, so it
    needs no space list."""
    context, state = chat_service._prepare_context(request, streaming=False, scope=TurnScope())
    decision, _, branch = bot_graph.choose_route(context, state['message'])
    if branch != 'n8n':
        return TurnScope(decision=decision)
    readable = chat_service._readable_collections(request.user)
    access = _access(request, readable)
    if access is None:
        return TurnScope(readable=readable, decision=decision)
    in_scope = chat_service.resolve_collection_scope(
        context.bot, request.user, request.collections, readable=[space.slug for space in readable],
    )
    return replace(_shared_scope(access, readable, in_scope), decision=decision)


def _spaces_with_hits(
    request: ChatRequest, context: 'bot_graph.TurnContext', state: 'bot_graph.TurnState', collections: list[str],
) -> list[str]:
    """The spaces among the question's best hits, best first. No LLM sees
    these hits; only the follow-up rewrite uses the shared one, on the
    history it may see."""
    bot = context.bot
    query = state['message']
    if chat_service._rewrite_applies(bot, state['history'], context.llm_provider):
        query = chat_service._rewrite_query(bot, query, state['history'], context.llm_provider) or query
    hits = retrieval_client.search(
        query=query, filters=bot.retrieval.filters.model_dump(exclude_none=True) or None,
        allowed_teams=chat_service._allowed_teams(bot, request.user), allowed_collections=collections,
        top_k=bot.retrieval.top_k, final_k=bot.retrieval.final_k, rerank=bot.retrieval.rerank,
    )
    hits = chat_service._apply_min_score(hits, chat_service._effective_min_score(bot))
    return list(dict.fromkeys(hit.collection or NO_COLLECTION_SENTINEL for hit in hits))


# --- running the scopes -------------------------------------------------------


class _Sections:
    """What the sections of one answer add up to."""

    def __init__(self, request: ChatRequest, scopes: list[TurnScope], started: float) -> None:
        self.request = request
        self.scopes = scopes
        self.started = started
        self.ttft_ms: float | None = None
        self.sources: list[Source] = []
        self.traces: list[ChatTrace] = []
        self.sections: list[SectionTrace] = []
        self.content_spaces: list[str] = []
        self.offset = 0
        self.outcomes: list[str | None] = []
        self.error: dict[str, str] | None = None
        self.usage = llm_service.current_turn_usage()

    def add(self, scope: TurnScope, text: str, sources: list[Source], trace: ChatTrace) -> None:
        self.sources += sources
        self.traces.append(trace)
        self.outcomes.append(trace.outcome)
        self.sections.append(SectionTrace(title=scope.title, collections=_slugs(scope), model=trace.model))
        self._count_on(text, sources)
        self.content_spaces += trace.content_spaces or []

    def guarded(self, trace: ChatTrace) -> None:
        self.outcomes.append(trace.outcome)

    def fail(
        self, scope: TurnScope, text: str = '', trace: ChatTrace | None = None, error: dict[str, str] | None = None,
    ) -> None:
        """`text` already went out when the section broke off, and stays."""
        self.outcomes.append(None)
        if self.error is None and error is not None:
            self.error = error
        self.sections.append(SectionTrace(title=scope.title, collections=_slugs(scope), failed=True))
        if text:
            self._count_on(text, [])
            self.content_spaces += (trace.content_spaces if trace else None) or _slugs(scope)

    def _count_on(self, text: str, sources: list[Source]) -> None:
        # The next section counts on from the highest number used so far.
        cited = [int(number) for group in chat_service._CITATION_RE.findall(text) for number in re.findall(r'\d+', group)]
        self.offset = max([self.offset, *(source.ref or 0 for source in sources), *(n for n in cited if n < 1000)])

    def outcome(self, base: ChatTrace) -> str | None:
        if 'answered' in self.outcomes:
            return 'answered'
        distinct = set(self.outcomes)
        if len(distinct) == 1:
            return distinct.pop() or 'other'
        return 'other' if distinct else base.outcome

    @property
    def all_failed(self) -> bool:
        return bool(self.sections) and all(section.failed for section in self.sections)

    def empty_reply(self) -> str:
        bot = load_bot(self.request.bot_id)
        return chat_service.guard_reply(
            bot.guard.no_context_reply, 'no_context', self.scopes[0].spaces_without_llm,
        )

    def left_out(self) -> str | None:
        names = self.scopes[0].left_out
        return _LEFT_OUT.format(limit=MAX_SECTIONS, names=', '.join(names)) if names else None

    def trace(self, guarded: ChatTrace | None) -> ChatTrace:
        base = self.traces[0] if self.traces else guarded
        assert base is not None
        timings: dict[str, float] = {}
        for trace in self.traces or [base]:
            for key, value in trace.timings_ms.items():
                timings[key] = timings.get(key, 0.0) + value
        # Not a sum: what the person waited for.
        timings.pop('ttft_ms', None)
        if self.ttft_ms is not None:
            timings['ttft_ms'] = self.ttft_ms
        timings['total_ms'] = _elapsed_ms(self.started)
        retrieval = _merged_retrieval([trace.retrieval for trace in self.traces if trace.retrieval]) or base.retrieval
        if retrieval is not None and retrieval.search is not None and len(self.outcomes) > 1:
            retrieval = retrieval.model_copy(update={
                'search': retrieval.search.model_copy(update={'index_version': None}),
            })
        return base.model_copy(update={
            'retrieval': retrieval,
            'model': ', '.join(dict.fromkeys(trace.model for trace in self.traces if trace.model)) or None,
            'timings_ms': timings,
            'suggestions': next((trace.suggestions for trace in self.traces if trace.suggestions), None),
            'sections': self.sections or None,
            'content_spaces': list(dict.fromkeys(self.content_spaces)) if self.sections else base.content_spaces,
            'outcome': self.outcome(base),
            'usage': bot_graph.token_usage(self.usage),
        })


def _slugs(scope: TurnScope) -> list[str]:
    return [space.slug for space in scope.readable or []]


def _merged_retrieval(traces: list[RetrievalTrace]) -> RetrievalTrace | None:
    if not traces:
        return None
    hits = [hit for trace in traces for hit in trace.hits]
    return traces[0].model_copy(update={
        'candidates': sum(trace.candidates for trace in traces),
        'used': sum(trace.used for trace in traces),
        'collections': list(dict.fromkeys(slug for trace in traces for slug in trace.collections)),
        'hits': [hit.model_copy(update={'rank': rank}) for rank, hit in enumerate(hits, start=1)],
    })


def _heading(scope: TurnScope) -> str:
    return f'### {" ".join(scope.title.split())}\n\n'


def _guarded(trace: ChatTrace) -> bool:
    return trace.guard is not None and trace.guard.triggered


def answer(request: ChatRequest) -> ChatResponse:
    with llm_service.counting_turn_usage():
        return _answer(request)


def _answer(request: ChatRequest) -> ChatResponse:
    started = time.perf_counter()
    scopes = _started(plan(request), started)
    if len(scopes) == 1:
        return chat_service.run_turn(request, scopes[0])
    result = _Sections(request, scopes, started)
    parts: list[str] = []
    guarded: ChatTrace | None = None
    failure: Exception | None = None
    for scope in scopes:
        try:
            response = chat_service.run_turn(request, replace(scope, source_offset=result.offset))
        except _SECTION_ERRORS as exc:
            logger.warning('answer section %r failed for bot %s: %s', scope.title, request.bot_id, exc)
            failure = failure or exc
            result.fail(scope)
            parts.append(f'{_heading(scope)}{_SECTION_FAILED}')
            continue
        if _guarded(response.trace):
            guarded = guarded or response.trace
            result.guarded(response.trace)
            continue
        result.add(scope, response.answer, response.sources, response.trace)
        parts.append(f'{_heading(scope)}{response.answer}')
    if failure is not None and not result.traces:
        raise failure
    if parts and (left_out := result.left_out()):
        parts.append(left_out)
    return ChatResponse(
        answer='\n\n'.join(parts) or result.empty_reply(), sources=result.sources, trace=result.trace(guarded),
    )


def _started(scopes: list[TurnScope], started: float) -> list[TurnScope]:
    """Planning counts as the first run's preparation."""
    return [replace(scopes[0], started=started), *scopes[1:]]


def stream(request: ChatRequest) -> Iterator[ChatStreamEvent | Keepalive]:
    """Like `answer`, as events. Not a generator itself: everything up to the
    first section's opening `trace` may still fail with an HTTP status."""
    with llm_service.counting_turn_usage():
        return _stream(request)


def _stream(request: ChatRequest) -> Iterator[ChatStreamEvent | Keepalive]:
    started = time.perf_counter()
    scopes = _started(plan(request), started)
    if len(scopes) == 1:
        return chat_service.start_turn_stream(request, scopes[0])
    result = _Sections(request, scopes, started)
    failure: Exception | None = None
    for index, scope in enumerate(scopes):
        try:
            first = chat_service.start_turn_stream(request, scope)
        except _SECTION_ERRORS as exc:
            logger.warning('answer section %r failed for bot %s: %s', scope.title, request.bot_id, exc)
            failure = failure or exc
            result.fail(scope, error=stream_error(exc))
            continue
        return _section_events(result, first, index)
    assert failure is not None
    raise failure


def _open(
    request: ChatRequest, scope: TurnScope, usage: llm_service.TurnUsage | None,
) -> Generator[Keepalive, None, Iterator[ChatStreamEvent | Keepalive]]:
    """`start_turn_stream` for a section of an answer already being sent: its
    search runs on a thread while keepalives go out, and stops when the
    client leaves."""
    cancel = threading.Event()
    outcome: queue.Queue = queue.Queue()

    def start() -> None:
        try:
            with llm_service.counting_turn_usage(usage):
                outcome.put(chat_service.start_turn_stream(request, scope, cancel))
        except Exception as exc:  # noqa: BLE001 -- raised again on the reader's side
            outcome.put(exc)

    threading.Thread(
        target=contextvars.copy_context().run, args=(start,), name='chat-section-start', daemon=True,
    ).start()
    opened = False
    try:
        while not opened:
            try:
                events = outcome.get(timeout=settings.stream_keepalive_seconds)
                opened = True
            except queue.Empty:
                yield KEEPALIVE
    finally:
        if not opened:
            cancel.set()
    if isinstance(events, Exception):
        raise events
    return events


def _section_events(
    result: _Sections, first: Iterator[ChatStreamEvent | Keepalive], start: int,
) -> Iterator[ChatStreamEvent | Keepalive]:
    """One `trace`, the sections' deltas under their headings, then one
    closing `trace`, `sources` and `done`. `first` is the section at `start`;
    those before it failed."""
    request, scopes = result.request, result.scopes
    guarded: ChatTrace | None = None
    written = False
    for index, scope in enumerate(scopes[start:], start=start):
        text: list[str] = []
        trace: ChatTrace | None = None
        sources: list[Source] = []
        failed = False
        error: dict[str, str] | None = None
        try:
            events = first if index == start else (
                yield from _open(request, replace(scope, source_offset=result.offset), result.usage)
            )
            with closing(events):
                for event in events:
                    if isinstance(event, ChatStreamTraceEvent):
                        if index == start and trace is None:
                            yield event
                            for missing in scopes[:start]:
                                yield ChatStreamDeltaEvent(
                                    text=f'{_separator(written)}{_heading(missing)}{_SECTION_FAILED}',
                                )
                                written = True
                        trace = event.trace
                    elif isinstance(event, ChatStreamDeltaEvent):
                        if not text:
                            if result.ttft_ms is None:
                                result.ttft_ms = _elapsed_ms(result.started)
                            yield ChatStreamDeltaEvent(text=_separator(written) + _heading(scope))
                        text.append(event.text)
                        yield event
                    elif isinstance(event, ChatStreamSourcesEvent):
                        sources = event.sources
                    elif isinstance(event, ChatStreamErrorEvent):
                        failed = True
                        if event.code is not None and event.stage is not None:
                            error = {'code': event.code, 'stage': event.stage}
                    elif not isinstance(event, ChatStreamDoneEvent):
                        yield event
        except Exception as exc:  # noqa: BLE001 -- the stream is running: one section never ends the others
            logger.warning('answer section %r failed for bot %s: %s', scope.title, request.bot_id, exc)
            failed = True
            error = stream_error(exc)
        if failed or trace is None:
            result.fail(scope, ''.join(text), trace, error)
            yield ChatStreamDeltaEvent(
                text=f'\n\n{_SECTION_FAILED}' if text else f'{_separator(written)}{_heading(scope)}{_SECTION_FAILED}',
            )
            written = True
        elif _guarded(trace):
            guarded = guarded or trace
            result.guarded(trace)
        else:
            result.add(scope, ''.join(text), sources, trace)
            written = written or bool(text)
    if result.all_failed and not result.traces and guarded is None:
        yield ChatStreamErrorEvent(detail=_ALL_FAILED, **(result.error or {'code': 'internal', 'stage': 'unknown'}))
        return
    if not written:
        for delta in llm_service.iter_text_deltas(result.empty_reply()):
            yield ChatStreamDeltaEvent(text=delta)
    elif left_out := result.left_out():
        yield ChatStreamDeltaEvent(text=f'\n\n{left_out}')
    yield ChatStreamTraceEvent(trace=result.trace(guarded))
    yield ChatStreamSourcesEvent(sources=result.sources)
    yield ChatStreamDoneEvent()


def _separator(written: bool) -> str:
    return '\n\n' if written else ''
