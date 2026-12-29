"""Structure tests for app/services/bot_graph.py's compiled turn graph --
the behaviour itself is covered end to end by test_chat_e2e/test_chat_stream/
test_chat_n8n*/test_chat_agent_turn/test_chat_multi_agent_turn, which ran
unchanged across the switch from chat.py's hand-rolled paths to this graph.
"""

import threading
from dataclasses import replace

import pytest

from app.schemas.bot import BotConfig
from app.schemas.chat import ChatUser, GuardTrace, RetrievalHit, RetrievalTrace, Source
from app.services import bot_graph
from app.services import router as router_service
from app.services.chat_common import _to_source
from app.services.llm import FakeLLM
from app.services.retrieval_client import RetrievedChunk, RetrievedChunkScores


def _bot(**overrides) -> BotConfig:
    data = {
        'id': 'graph-bot', 'name': 'Graph Bot', 'model': {'model': 'fake-chat'},
        'system_prompt': 'Du bist ein Test-Bot.', 'retrieval': {'enabled': True},
    }
    data.update(overrides)
    return BotConfig.model_validate(data)


def _decision(intent: str, *, needs_retrieval: bool) -> router_service.RouterDecision:
    return router_service.RouterDecision(
        intent=intent, confidence=0.9, needs_retrieval=needs_retrieval, needs_tool=intent in ('action', 'complex'),
    )


def test_graph_topology_matches_the_documented_pipeline():
    graph = bot_graph.COMPILED.get_graph()
    nodes = set(graph.nodes) - {'__start__', '__end__'}
    assert nodes == {
        'route', 'n8n_smalltalk', 'n8n_scope', 'agent_prepare', 'unsupported', 'blocked', 'intake', 'overview', 'knowledge',
        'conversational', 'trace', 'n8n_call', 'agent_single', 'agent_multi', 'generate', 'suggest', 'finish',
    }
    edges = {(edge.source, edge.target) for edge in graph.edges}
    # Every pre-trace branch feeds the single `trace` node; every post-trace
    # worker ends in `generate` -> `suggest` -> `finish` -> END.
    for node in bot_graph._PRE_TRACE_NODES:
        assert ('route', node) in edges and (node, 'trace') in edges
    for node in bot_graph._POST_TRACE_NODES:
        assert ('trace', node) in edges
    for node in ('n8n_call', 'agent_single', 'agent_multi'):
        assert (node, 'generate') in edges
    assert ('generate', 'suggest') in edges and ('suggest', 'finish') in edges and ('finish', '__end__') in edges
    assert graph.draw_mermaid()


def test_branch_selection_per_bot_kind_and_intent():
    plain = _bot()
    assert bot_graph._choose_branch(plain, _decision('conversational', needs_retrieval=False)) == 'conversational'
    assert bot_graph._choose_branch(plain, _decision('knowledge', needs_retrieval=True)) == 'knowledge'
    assert bot_graph._choose_branch(plain, _decision('overview', needs_retrieval=True)) == 'overview'
    assert bot_graph._choose_branch(plain, _decision('document', needs_retrieval=False)) == 'unsupported'
    # `complex` with retrieval falls back to a knowledge turn instead of the V1 reply.
    assert bot_graph._choose_branch(plain, _decision('complex', needs_retrieval=True)) == 'knowledge'

    n8n = _bot(model={'provider': 'n8n', 'model': 'flow'}, n8n={'webhook_url': 'https://n8n.example/hook'})
    assert bot_graph._choose_branch(n8n, _decision('conversational', needs_retrieval=False)) == 'n8n_smalltalk'
    assert bot_graph._choose_branch(n8n, _decision('document', needs_retrieval=False)) == 'n8n'

    subagent = {'id': 'hr', 'name': 'HR', 'mission': 'HR-Fragen', 'collections': ['hr']}
    single = _bot(agent={'enabled': True, 'subagents': [subagent]})
    assert bot_graph._choose_branch(single, _decision('knowledge', needs_retrieval=True)) == 'agent'
    assert bot_graph._choose_branch(single, _decision('conversational', needs_retrieval=False)) == 'conversational'
    multi = _bot(agent={'enabled': True, 'subagents': [subagent, {**subagent, 'id': 'it', 'name': 'IT'}]})
    assert bot_graph._choose_branch(multi, _decision('action', needs_retrieval=False)) == 'multi_agent'
    # A central-provider override without declared tool support falls back to RAG.
    no_tools = multi.model_copy(update={'model': multi.model.model_copy(update={'provider': 'openai', 'supports_tools': None})})
    assert bot_graph._choose_branch(no_tools, _decision('knowledge', needs_retrieval=True)) == 'knowledge'


@pytest.mark.parametrize('message', [
    'Ich möchte eine Mail an Anna schicken',
    'Ich brauche einen Flug nach Rom - buche ihn für Montag',
    'Wie storniere ich meine Reise?',
])
def test_an_action_verb_reaches_the_flow_and_the_agents_without_retrieval(message):
    n8n = _bot(
        model={'provider': 'n8n', 'model': 'flow'}, n8n={'webhook_url': 'https://n8n.example/hook'},
        retrieval={'enabled': False},
    )
    subagents = [{'id': name, 'name': name, 'mission': name, 'collections': [name]} for name in ('hr', 'it')]
    agent = _bot(agent={'enabled': True, 'subagents': subagents}, retrieval={'enabled': False})
    assert bot_graph._choose_branch(n8n, router_service.route(message, n8n)) == 'n8n'
    assert bot_graph._choose_branch(agent, router_service.route(message, agent)) == 'multi_agent'


def test_topic_block_and_intake_branches_come_first():
    blocked = replace(_decision('knowledge', needs_retrieval=True), blocked_topic='Politik')
    plain = _bot()
    assert bot_graph._choose_branch(plain, blocked, intake_pending=True) == 'blocked'
    knowledge = _decision('knowledge', needs_retrieval=True)
    assert bot_graph._choose_branch(plain, knowledge, intake_pending=True) == 'intake'
    assert bot_graph._choose_branch(plain, _decision('complex', needs_retrieval=True), intake_pending=True) == 'intake'
    # Small talk never triggers the intake question -- except as a re-ask.
    smalltalk = _decision('conversational', needs_retrieval=False)
    assert bot_graph._choose_branch(plain, smalltalk, intake_pending=True) == 'conversational'
    assert bot_graph._choose_branch(plain, smalltalk, intake_pending=True, intake_retry=True) == 'intake'
    # n8n bots get the topic block too.
    n8n = _bot(model={'provider': 'n8n', 'model': 'flow'}, n8n={'webhook_url': 'https://n8n.example/hook'})
    assert bot_graph._choose_branch(n8n, blocked) == 'blocked'


def test_trace_node_names_the_model_only_on_the_direct_path():
    bot = _bot()
    written = []

    class _Runtime:
        context = bot_graph.TurnContext(
            bot=bot, user=ChatUser(id='u'), requested_collections=None, readable_slugs=None, llm_provider=FakeLLM(),
            main_llm_factory=FakeLLM, memory=False, streaming=True, cancel=threading.Event(),
        )
        stream_writer = staticmethod(written.append)

    base = {'timings_ms': {'router_ms': 1.0}, 'decision': _decision('knowledge', needs_retrieval=True)}
    bot_graph._trace({**base, 'branch': 'knowledge'}, _Runtime())
    bot_graph._trace({**base, 'branch': 'knowledge', 'final_answer': 'guard reply'}, _Runtime())
    bot_graph._trace({**base, 'branch': 'agent'}, _Runtime())
    assert [event.trace.model for event in written] == ['fake-chat', None, None]
    assert written[0].trace.timings_ms == {'router_ms': 1.0}


def _runtime(written, *, streaming=True):
    class _Runtime:
        context = bot_graph.TurnContext(
            bot=_bot(), user=ChatUser(id='u'), requested_collections=None, readable_slugs=None,
            llm_provider=FakeLLM(), main_llm_factory=FakeLLM, memory=False, streaming=streaming,
            cancel=threading.Event(),
        )
        stream_writer = staticmethod(written.append)

    return _Runtime()


def test_ttft_covers_pre_decided_answers_and_only_streaming_turns():
    base = {
        'timings_ms': {'prepare_context_ms': 1.0}, 'total_start': 0.0, 'branch': 'knowledge',
        'decision': _decision('knowledge', needs_retrieval=True),
    }
    runtime = _runtime([])
    bot_graph._generate({**base, 'final_answer': 'guard reply'}, runtime)
    finished = bot_graph._finish(base, runtime)
    assert list(finished['timings_ms']) == ['prepare_context_ms', 'ttft_ms', 'total_ms']
    assert finished['timings_ms']['ttft_ms'] <= finished['timings_ms']['total_ms']

    # No delta written (e.g. an empty n8n answer) -> no ttft_ms.
    assert 'ttft_ms' not in bot_graph._finish(base, _runtime([]))['timings_ms']
    # The blocking route has none either.
    blocking = _runtime([], streaming=False)
    bot_graph._generate({**base, 'final_answer': 'guard reply'}, blocking)
    assert 'ttft_ms' not in bot_graph._finish(base, blocking)['timings_ms']


def test_timings_are_merged_never_mutated():
    state = {'timings_ms': {'router_ms': 1.0}, 'total_start': 0.0}
    merged = bot_graph._timing(state, 'llm_ms', 0.0)
    assert set(merged) == {'router_ms', 'llm_ms'}
    assert state['timings_ms'] == {'router_ms': 1.0}


def test_agent_single_stops_without_llm_calls_when_the_client_disconnected():
    # The single-subagent path forwards the turn's cancel Event.
    bot = _bot(agent={
        'enabled': True, 'subagents': [{'id': 'it', 'name': 'IT', 'mission': 'IT-Fragen.', 'collections': ['it-docs']}],
    })
    subagent_llm = FakeLLM()
    calls = []
    subagent_llm.chat_with_tools = lambda *args, **kwargs: calls.append(args)
    runtime = _runtime([])
    runtime.context = replace(runtime.context, bot=bot)
    runtime.context.cancel.set()
    state = {
        'subagent': bot.agent.subagents[0], 'message': 'q', 'history': [], 'agent_scope': ['it-docs'],
        'subagent_llm_provider': subagent_llm, 'allowed_teams': None, 'timings_ms': {},
    }

    update = bot_graph._agent_single(state, runtime)

    assert calls == []
    assert update['agent_trace'].subagents[0].status == 'failed'


def test_continue_search_routes_an_open_question_like_a_knowledge_question(monkeypatch):
    # The router calls the open question small talk; "Weitersuchen" still searches.
    monkeypatch.setattr(router_service, 'route', lambda *a, **k: _decision('conversational', needs_retrieval=False))
    subagent = {'id': 'hr', 'name': 'HR', 'mission': 'HR-Fragen', 'collections': ['hr']}

    def _branch(bot, *, continue_search=True):
        runtime = _runtime([])
        runtime.context = replace(runtime.context, bot=bot, continue_search=continue_search)
        return bot_graph._route({'message': 'q', 'timings_ms': {}}, runtime)

    assert _branch(_bot(), continue_search=False)['branch'] == 'conversational'
    routed = _branch(_bot())
    assert routed['branch'] == 'knowledge' and routed['decision'].needs_retrieval is True
    # An agent bot keeps its agent, with or without its own retrieval.
    assert _branch(_bot(agent={'enabled': True, 'subagents': [subagent]}))['branch'] == 'agent'
    no_rag = _bot(retrieval={'enabled': False}, agent={'enabled': True, 'subagents': [subagent]})
    assert _branch(no_rag)['branch'] == 'agent'
    # A bot that can neither search nor run an agent keeps the router's branch.
    plain = _branch(_bot(retrieval={'enabled': False}))
    assert plain['branch'] == 'conversational' and plain['decision'].intent == 'conversational'


_SUGGEST_PASSAGE = '[source 1] a.pdf\nText aus a.pdf'


def _suggest_state():
    # As `_cited` leaves it: the source the answer cites carries its number,
    # and the turn's messages hold the retrieved `[source N]` passage.
    source = Source(document_id='d1', chunk_id=1, source='a.pdf', ref=1)
    return {
        'message': 'q', 'answer': 'a [1]', 'sources': [source], 'branch': 'knowledge', 'timings_ms': {},
        'messages': [
            {'role': 'system', 'content': 'Du bist ein Test-Bot.'},
            {'role': 'system', 'content': _SUGGEST_PASSAGE},
            {'role': 'user', 'content': 'q'},
        ],
    }


def _suggest_runtime(**bot_overrides):
    # Suggestions are off by default: the bot opts in.
    runtime = _runtime([])
    runtime.context = replace(runtime.context, bot=_bot(suggestions=True, **bot_overrides))
    return runtime


def test_suggest_passes_the_turns_retrieved_passages(monkeypatch):
    calls = []
    monkeypatch.setattr(bot_graph.chat_service, '_suggestions', lambda *args: calls.append(args))
    bot_graph._suggest(_suggest_state(), _suggest_runtime())
    assert len(calls) == 1 and calls[0][-1] == _SUGGEST_PASSAGE


def test_no_suggestions_by_default_or_without_retrieved_passages(monkeypatch):
    monkeypatch.setattr(
        bot_graph.chat_service, '_suggestions', lambda *a, **k: pytest.fail('no suggestions call expected'),
    )
    # A bot that leaves `suggestions` unset follows the runtime default: off.
    assert bot_graph._suggest(_suggest_state(), _runtime([])) == {}
    # Opted in, but nothing to ground them in (no `[source N]` passages, and
    # a multi_agent turn without a facts block).
    for messages in ([], [{'role': 'system', 'content': 'Du bist ein Test-Bot.'}]):
        state = {**_suggest_state(), 'messages': messages, 'branch': 'multi_agent', 'answer_context': ''}
        assert bot_graph._suggest(state, _suggest_runtime()) == {}


def test_suggest_grounds_a_multi_agent_turn_in_its_facts_block(monkeypatch):
    # A multi_agent turn builds no `messages`; its answer's facts block
    # (agent_graph.py's `answer_context`) grounds the follow-ups instead,
    # without the answer instructions in front of it.
    calls = []
    monkeypatch.setattr(bot_graph.chat_service, '_suggestions', lambda *args: calls.append(args))
    facts = '[source 1] (IT) VPN braucht das Zertifikat.'
    state = {
        **_suggest_state(), 'branch': 'multi_agent', 'messages': [],
        'answer_context': f'Answer using only the facts below.\n\n{facts}',
    }
    bot_graph._suggest(state, _suggest_runtime())
    assert len(calls) == 1 and calls[0][-1] == facts


def test_no_suggestions_for_an_answer_that_cites_none_of_its_sources(monkeypatch):
    # The answer listed the spaces from the system prompt; the chunks the
    # search returned were unrelated, and follow-ups built on them mislead.
    monkeypatch.setattr(
        bot_graph.chat_service, '_suggestions', lambda *a, **k: pytest.fail('no suggestions for an uncited answer'),
    )
    uncited = {**_suggest_state(), 'answer': 'Ich habe Zugriff auf Beihilfe.'}
    uncited['sources'] = [source.model_copy(update={'ref': None, 'uncited': True}) for source in uncited['sources']]
    for branch in ('knowledge', 'overview'):
        assert bot_graph._suggest({**uncited, 'branch': branch}, _suggest_runtime()) == {}


def test_suggest_gives_up_at_its_deadline_or_a_cancelled_turn(monkeypatch):
    # A hanging provider costs the suggestions, never the closing events.
    release = threading.Event()
    monkeypatch.setattr(
        bot_graph.chat_service, '_suggestions', lambda *a, **k: release.wait(5) and None,
    )
    monkeypatch.setattr(bot_graph.settings, 'chat_suggestions_timeout_seconds', 0.2)
    runtime = _suggest_runtime()
    try:
        update = bot_graph._suggest(_suggest_state(), runtime)
        assert update['suggestions'] is None and update['timings_ms']['suggest_ms'] < 2_000

        monkeypatch.setattr(bot_graph.settings, 'chat_suggestions_timeout_seconds', 30.0)
        threading.Timer(0.1, runtime.context.cancel.set).start()
        update = bot_graph._suggest(_suggest_state(), runtime)
        assert update['suggestions'] is None and update['timings_ms']['suggest_ms'] < 2_000
    finally:
        release.set()


# --- generate: client cancel -----------------------------------------


class _ClosingStream:
    """A provider whose stream records being closed and keeps its own
    generator alive (so only an explicit close ends it)."""

    def __init__(self, *deltas: str) -> None:
        self.deltas = deltas
        self.closed = False
        self.inner = None

    def chat(self, messages, model=None, temperature=None):
        raise AssertionError('a streaming turn must not call chat()')

    def chat_stream(self, messages, model=None, temperature=None):
        def _gen():
            try:
                yield from self.deltas
            finally:
                self.closed = True
        self.inner = _gen()
        return self.inner


def _generate_runtime(provider, written, *, cancel_after_first=False):
    cancel = threading.Event()

    def _write(event):
        written.append(event)
        if cancel_after_first:
            cancel.set()

    class _Runtime:
        context = bot_graph.TurnContext(
            bot=_bot(), user=ChatUser(id='u'), requested_collections=None, readable_slugs=None,
            llm_provider=provider, main_llm_factory=FakeLLM, memory=False, streaming=True, cancel=cancel,
        )
        stream_writer = staticmethod(_write)

    return _Runtime()


def _generate_state():
    return {
        'timings_ms': {}, 'total_start': 0.0, 'branch': 'conversational',
        'messages': [{'role': 'user', 'content': 'hi'}],
    }


def test_generate_stops_streaming_and_closes_the_llm_stream_when_cancelled():
    provider = _ClosingStream('Eins ', 'zwei ', 'drei')
    written = []
    result = bot_graph._generate(_generate_state(), _generate_runtime(provider, written, cancel_after_first=True))

    assert [event.text for event in written] == ['Eins ']
    assert provider.closed is True
    assert result == {'errored': True, 'streamed': True}


def test_generate_streams_every_delta_without_cancel():
    provider = _ClosingStream('Eins ', 'zwei ', 'drei')
    written = []
    result = bot_graph._generate(_generate_state(), _generate_runtime(provider, written))

    assert [event.text for event in written] == ['Eins ', 'zwei ', 'drei']
    assert result['answer'] == 'Eins zwei drei'
    assert result['streamed'] is True
    assert 'errored' not in result
    assert 'llm_ms' in result['timings_ms']


@pytest.mark.parametrize(('branch', 'reason', 'outcome'), [
    ('knowledge', None, 'answered'),
    ('conversational', None, 'answered'),
    ('overview', None, 'answered'),
    ('agent', None, 'answered'),
    ('multi_agent', None, 'answered'),
    ('n8n', None, 'answered'),
    ('knowledge', 'clarify', 'clarify'),
    ('intake', 'intake', 'clarify'),
    ('knowledge', 'no_context', 'no_context'),
    ('n8n', 'no_context', 'no_context'),
    ('agent', 'no_context', 'no_context'),
    ('knowledge', 'no_collections', 'no_context'),
    ('blocked', 'blocked_topic', 'refused'),
    ('knowledge', 'filter_excluded_all', 'other'),
    ('unsupported', None, 'other'),
    ('n8n_smalltalk', None, 'other'),
])
def test_turn_outcome_maps_branch_and_guard(branch, reason, outcome):
    state = {'branch': branch, 'guard': GuardTrace(triggered=True, reason=reason) if reason else None}
    assert bot_graph.turn_outcome(state) == outcome


def test_turn_outcome_of_an_unknown_guard_reason_is_other():
    assert bot_graph.turn_outcome({'branch': 'knowledge', 'guard': GuardTrace(triggered=True, reason='new')}) == 'other'


def test_opening_trace_has_no_outcome_and_the_closing_trace_has_it():
    written = []
    runtime = _runtime(written)
    state = {
        'timings_ms': {}, 'total_start': 0.0, 'branch': 'blocked',
        'decision': _decision('knowledge', needs_retrieval=True),
        'guard': GuardTrace(triggered=True, reason='blocked_topic', topic='Politik'), 'final_answer': 'Nein.',
    }
    bot_graph._trace(state, runtime)
    bot_graph._finish({**state, 'streamed': True}, runtime)
    traces = [event.trace for event in written if event.type == 'trace']
    assert [trace.outcome for trace in traces] == [None, 'refused']


def _chunk(chunk_id: int, **overrides) -> RetrievedChunk:
    data = {
        'chunk_id': chunk_id, 'document_id': f'doc-{chunk_id}', 'text': f'Text {chunk_id}', 'source': 'upload',
        'original_filename': f'{chunk_id}.pdf', 'page_start': 1, 'page_end': 1, 'document_version': 1,
        'heading_path': [], 'scores': RetrievedChunkScores(rrf=0.5),
        'source_job_id': f'job-{chunk_id}', 'lineage_id': f'lineage-{chunk_id}', 'citation_id': f'job-{chunk_id}:h',
    }
    data.update(overrides)
    return RetrievedChunk(**data)


def test_sources_carry_lineage_and_citation_ids():
    source = _to_source(_chunk(3))
    assert (source.lineage_id, source.citation_id) == ('lineage-3', 'job-3:h')
    assert (_to_source(_chunk(4, lineage_id=None, citation_id=None)).lineage_id) is None


def _hits_state(branch: str, sources: list[Source]) -> dict:
    hits = [
        RetrievalHit(rank=rank, document_id=f'doc-{rank}', chunk_id=rank, lineage_id=f'lineage-{rank}', used=True)
        for rank in (1, 2, 3)
    ]
    return {
        'timings_ms': {}, 'branch': branch, 'decision': _decision('knowledge', needs_retrieval=True),
        'retrieval_trace': RetrievalTrace(candidates=3, used=3, hits=hits), 'sources': sources,
    }


def _context() -> bot_graph.TurnContext:
    return _runtime([]).context


def test_knowledge_hits_are_cited_exactly_when_the_answer_cites_their_source():
    sources = [_to_source(_chunk(rank)) for rank in (1, 2, 3)]
    cited = bot_graph._cited({'branch': 'knowledge', 'sources': sources}, 'Laut [1] und [3].')['sources']
    trace = bot_graph._build_trace(_hits_state('knowledge', cited), _context(), model=None)
    assert [hit.cited for hit in trace.retrieval.hits] == [True, False, True]
    assert [hit.lineage_id for hit in trace.retrieval.hits] == ['lineage-1', 'lineage-2', 'lineage-3']


def test_knowledge_hits_are_not_cited_when_the_answer_cites_nothing():
    sources = [_to_source(_chunk(rank)) for rank in (1, 2, 3)]
    uncited = bot_graph._cited({'branch': 'overview', 'sources': sources}, 'Ohne Verweis.')['sources']
    trace = bot_graph._build_trace(_hits_state('overview', uncited), _context(), model=None)
    assert [hit.cited for hit in trace.retrieval.hits] == [False, False, False]


@pytest.mark.parametrize('reason', ['clarify', 'no_context'])
def test_knowledge_hits_are_not_cited_when_the_guard_answered(reason):
    state = {**_hits_state('knowledge', []), 'guard': GuardTrace(triggered=True, reason=reason)}
    guarded = bot_graph._build_trace(state, _context(), model=None)
    assert [hit.cited for hit in guarded.retrieval.hits] == [False, False, False]


@pytest.mark.parametrize('branch', ['agent', 'multi_agent'])
def test_agent_hits_leave_cited_unknown(branch):
    sources = [_to_source(_chunk(1))]
    trace = bot_graph._build_trace(_hits_state(branch, sources), _context(), model=None)
    assert [hit.cited for hit in trace.retrieval.hits] == [None, None, None]
