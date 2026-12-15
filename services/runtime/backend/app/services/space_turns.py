"""One answer, one LLM per knowledge space (ADR 0011).

A knowledge space may have its own LLM; the others share the bot's (global)
one once an admin approved it. `plan` turns a question into the scopes it
needs, each for exactly one LLM. Almost always that is one, and the turn runs
as before. When the question finds something in spaces with different LLMs,
every one of them writes its own section from its own spaces only: its own
search, context, glossary and history. Nothing is merged by a further LLM,
because that one would see content it has no access to.
"""

import logging
import re
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace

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
from app.services import chat as chat_service
from app.services import llm as llm_service
from app.services.botconfig import load_bot
from app.services.chat import NO_COLLECTION_SENTINEL, TurnScope
from app.services.chat_common import Keepalive, _elapsed_ms

logger = logging.getLogger(__name__)

# Each section is at least one LLM call.
MAX_SECTIONS = 5
_TITLE_SPACES = 3
_SEARCH_BRANCHES = frozenset({'knowledge', 'agent', 'multi_agent'})
# German, user-facing like chat.py's fixed replies.
_SECTION_FAILED = 'Für diesen Bereich konnte keine Antwort erzeugt werden.'
_ALL_FAILED = 'Das Sprachmodell ist derzeit nicht erreichbar. Bitte versuche es später erneut.'


def plan(request: ChatRequest) -> list[TurnScope]:
    """The scopes this question needs, the shared one first. Raises what the
    turn itself would raise before its first event (bot lookup, permissions,
    Retrieval or the control plane unavailable)."""
    bot = load_bot(request.bot_id)
    chat_service._check_permissions(bot, request.user)
    if not bot.retrieval.enabled or bot.model.provider == 'n8n':
        # No space content at all, or an external flow: the n8n scope is
        # limited to approved spaces where it is resolved.
        return [TurnScope()]
    try:
        readable = chat_service._readable_collections(request.user)
    except (retrieval_client.RetrievalUnavailable, retrieval_client.RetrievalError) as exc:
        # A conversational turn does not need Retrieval; a knowledge turn
        # asks again and reports the outage.
        logger.warning('knowledge spaces not available for bot %s: %s', bot.id, exc)
        return [TurnScope(history_spaces=frozenset())]
    access = chat_service.fetch_space_llm([space.slug for space in readable])
    if access is None:
        return [TurnScope(readable=readable)]

    by_slug = {space.slug: space for space in readable}
    in_scope = chat_service.resolve_collection_scope(bot, request.user, request.collections, readable=list(by_slug))
    without_llm = tuple(by_slug[slug].name for slug in in_scope if slug in by_slug and access.mode(slug) == 'none')
    approved = [space for space in readable if access.mode(space.slug) == 'global']
    own = [slug for slug in in_scope if slug in by_slug and access.mode(slug) == 'own']

    def own_scope(slug: str) -> TurnScope:
        return TurnScope(
            readable=[by_slug[slug]], own=access.spaces[slug], knowledge_memory_mode=access.knowledge_memory_mode,
            history_spaces=frozenset({slug}), spaces_without_llm=without_llm, title=by_slug[slug].name,
        )

    shared = TurnScope(
        readable=approved, named_only=tuple(replace(by_slug[slug], description=None) for slug in own),
        knowledge_memory_mode=access.knowledge_memory_mode, spaces_without_llm=without_llm,
        # With every readable space approved there is nothing to keep apart.
        history_spaces=None if len(approved) == len(readable) else frozenset(
            [*(space.slug for space in approved), NO_COLLECTION_SENTINEL]
        ),
    )
    if not own:
        return [shared]
    shared_slugs = [slug for slug in in_scope if slug == NO_COLLECTION_SENTINEL or access.mode(slug) == 'global']
    if not shared_slugs and len(own) == 1:
        return [own_scope(own[0])]

    # Spaces with different LLMs: route once, then let a search decide which
    # of them have something to say.
    context, state = chat_service._prepare_context(request, streaming=False, scope=shared)
    decision, _, branch = bot_graph.choose_route(context, state['message'])
    shared = replace(shared, decision=decision)
    if branch == 'overview':
        names = {slug: by_slug[slug].name for slug in in_scope if slug in by_slug}
        found = [slug for slug in chat_service.named_spaces(state['message'], names) if access.mode(slug) != 'none']
    elif branch in _SEARCH_BRANCHES:
        found = _spaces_with_hits(request, context, state, [*shared_slugs, *own])
    else:
        return [shared]
    shared_found = [slug for slug in found if slug in shared_slugs]
    own_found = [slug for slug in found if slug not in shared_slugs]
    if not own_found:
        return [shared] if shared_found or shared_slugs else [replace(own_scope(own[0]), decision=decision)]
    if not shared_found and len(own_found) == 1:
        return [replace(own_scope(own_found[0]), decision=decision)]
    scopes = [replace(own_scope(slug), decision=decision) for slug in own_found]
    if shared_found:
        titles = [by_slug[slug].name for slug in shared_found if slug in by_slug][:_TITLE_SPACES]
        scopes.insert(0, replace(shared, title=', '.join(titles) or 'Dokumente ohne Wissensbereich'))
    if len(scopes) > MAX_SECTIONS:
        logger.info('bot %s: %d of %d answer sections left out', bot.id, len(scopes) - MAX_SECTIONS, len(scopes))
    return [replace(scope, section=True) for scope in scopes[:MAX_SECTIONS]]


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

    def __init__(self, request: ChatRequest, scopes: list[TurnScope]) -> None:
        self.request = request
        self.scopes = scopes
        self.started = time.perf_counter()
        self.sources: list[Source] = []
        self.traces: list[ChatTrace] = []
        self.sections: list[SectionTrace] = []
        self.offset = 0

    def add(self, scope: TurnScope, text: str, sources: list[Source], trace: ChatTrace) -> None:
        self.sources += sources
        self.traces.append(trace)
        self.sections.append(SectionTrace(title=scope.title, collections=_slugs(scope), model=trace.model))
        # The next section counts on from the highest number used so far.
        cited = [int(number) for group in chat_service._CITATION_RE.findall(text) for number in re.findall(r'\d+', group)]
        self.offset = max([self.offset, *(source.ref or 0 for source in sources), *(n for n in cited if n < 1000)])

    def fail(self, scope: TurnScope) -> None:
        self.sections.append(SectionTrace(title=scope.title, collections=_slugs(scope), failed=True))

    @property
    def all_failed(self) -> bool:
        return bool(self.sections) and all(section.failed for section in self.sections)

    def empty_reply(self) -> str:
        bot = load_bot(self.request.bot_id)
        return chat_service.guard_reply(
            bot.guard.no_context_reply, 'no_context', self.scopes[0].spaces_without_llm,
        )

    def trace(self, guarded: ChatTrace | None) -> ChatTrace:
        base = self.traces[0] if self.traces else guarded
        assert base is not None
        timings: dict[str, float] = {}
        for trace in self.traces or [base]:
            for key, value in trace.timings_ms.items():
                timings[key] = timings.get(key, 0.0) + value
        timings['total_ms'] = _elapsed_ms(self.started)
        return base.model_copy(update={
            'retrieval': _merged_retrieval([trace.retrieval for trace in self.traces if trace.retrieval]) or base.retrieval,
            'model': ', '.join(dict.fromkeys(trace.model for trace in self.traces if trace.model)) or None,
            'timings_ms': timings,
            'suggestions': next((trace.suggestions for trace in self.traces if trace.suggestions), None),
            'sections': self.sections,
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
    scopes = plan(request)
    if len(scopes) == 1:
        return chat_service.run_turn(request, scopes[0])
    result = _Sections(request, scopes)
    parts: list[str] = []
    guarded: ChatTrace | None = None
    failure: Exception | None = None
    for scope in scopes:
        try:
            response = chat_service.run_turn(request, replace(scope, source_offset=result.offset))
        except (llm_service.LLMError, retrieval_client.RetrievalUnavailable, retrieval_client.RetrievalError) as exc:
            logger.warning('answer section %r failed for bot %s: %s', scope.title, request.bot_id, exc)
            failure = failure or exc
            result.fail(scope)
            parts.append(f'{_heading(scope)}{_SECTION_FAILED}')
            continue
        if _guarded(response.trace):
            guarded = guarded or response.trace
            continue
        result.add(scope, response.answer, response.sources, response.trace)
        parts.append(f'{_heading(scope)}{response.answer}')
    if failure is not None and not result.traces:
        raise failure
    return ChatResponse(
        answer='\n\n'.join(parts) or result.empty_reply(), sources=result.sources, trace=result.trace(guarded),
    )


def stream(request: ChatRequest) -> Iterator[ChatStreamEvent | Keepalive]:
    """Like `answer`, as events. Not a generator itself: everything up to the
    first section's opening `trace` may still fail with an HTTP status."""
    scopes = plan(request)
    first = chat_service.start_turn_stream(request, scopes[0])
    return first if len(scopes) == 1 else _section_events(request, scopes, first)


def _section_events(
    request: ChatRequest, scopes: list[TurnScope], first: Iterator[ChatStreamEvent | Keepalive],
) -> Iterator[ChatStreamEvent | Keepalive]:
    """One `trace`, the sections' deltas under their headings, then one
    closing `trace`, `sources` and `done`."""
    result = _Sections(request, scopes)
    guarded: ChatTrace | None = None
    written = False
    for index, scope in enumerate(scopes):
        text: list[str] = []
        trace: ChatTrace | None = None
        sources: list[Source] = []
        failed = False
        prefix = ('\n\n' if written else '') + _heading(scope)
        try:
            events = first if index == 0 else chat_service.start_turn_stream(
                request, replace(scope, source_offset=result.offset),
            )
            with closing(events):
                for event in events:
                    if isinstance(event, ChatStreamTraceEvent):
                        if index == 0 and trace is None:
                            yield event
                        trace = event.trace
                    elif isinstance(event, ChatStreamDeltaEvent):
                        if not text:
                            yield ChatStreamDeltaEvent(text=prefix)
                        text.append(event.text)
                        yield event
                    elif isinstance(event, ChatStreamSourcesEvent):
                        sources = event.sources
                    elif isinstance(event, ChatStreamErrorEvent):
                        failed = True
                    elif not isinstance(event, ChatStreamDoneEvent):
                        yield event
        except Exception as exc:  # noqa: BLE001 -- the stream is running: one section never ends the others
            logger.warning('answer section %r failed for bot %s: %s', scope.title, request.bot_id, exc)
            failed = True
        if failed or trace is None:
            result.fail(scope)
            yield ChatStreamDeltaEvent(text=f'\n\n{_SECTION_FAILED}' if text else f'{prefix}{_SECTION_FAILED}')
            written = True
        elif _guarded(trace):
            guarded = guarded or trace
        else:
            result.add(scope, ''.join(text), sources, trace)
            written = written or bool(text)
    if result.all_failed and not result.traces and guarded is None:
        yield ChatStreamErrorEvent(detail=_ALL_FAILED)
        return
    if not written:
        for delta in llm_service.iter_text_deltas(result.empty_reply()):
            yield ChatStreamDeltaEvent(text=delta)
    yield ChatStreamTraceEvent(trace=result.trace(guarded))
    yield ChatStreamSourcesEvent(sources=result.sources)
    yield ChatStreamDoneEvent()
