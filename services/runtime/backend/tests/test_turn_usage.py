import json
import re
import threading
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest
import yaml
from pydantic import SecretStr

from app.core.config import settings
from app.schemas.bot import BotConfig
from app.schemas.chat import ChatRequest
from app.services import botconfig
from app.services import chat as chat_module
from app.services import llm as llm_service
from app.services.botconfig import bot_version, list_bots
from app.services.botconfig import load_bot as real_load_bot
from app.services.chat import _QUERY_REWRITE_SYSTEM_PROMPT, _SUGGESTIONS_SYSTEM_PROMPT
from app.services.llm import (
    FakeLLM,
    LLMError,
    LLMResult,
    LLMStreamResult,
    LLMToolResult,
    LLMUsage,
    ToolCall,
    TurnUsage,
    counted_chat,
    counted_chat_with_tools,
    counting_turn_usage,
    iter_chat_stream,
)
from tests.conftest import AUTH_HEADERS, client
from tests.test_chat_e2e import (
    _LEGAL_BODY,
    _FakeResponse,
    _chunk,
    _readable_collections_response,
    _search_response,
)
from tests.test_chat_stream import _parse_sse_events
from tests.test_llm import _FakeResponse as _LLMResponse
from tests.test_llm import _FakeStreamCtx, _FakeStreamResponse, _provider
from tests.test_space_turns import _ask, n8n_world, world  # noqa: F401 -- fixtures

_VERSION = re.compile(r'^cfg-[0-9a-f]{16}$')




def test_turn_usage_sums_every_reported_call():
    usage = TurnUsage()
    for prompt, completion in ((10, 2), (7, 1)):
        usage.call_started()
        usage.call_finished(LLMUsage(prompt_tokens=prompt, completion_tokens=completion))
    assert usage.totals() == LLMUsage(prompt_tokens=17, completion_tokens=3)


def test_turn_usage_without_any_call_is_zero():
    assert TurnUsage().totals() == LLMUsage(prompt_tokens=0, completion_tokens=0)


def test_turn_usage_is_unknown_when_one_call_reported_nothing():
    usage = TurnUsage()
    usage.call_started()
    usage.call_finished(LLMUsage(prompt_tokens=10, completion_tokens=2))
    usage.call_started()
    usage.call_finished(None)
    assert usage.totals() is None


def test_turn_usage_is_unknown_while_a_call_still_runs():
    usage = TurnUsage()
    usage.call_started()
    assert usage.totals() is None
    usage.call_finished(LLMUsage(prompt_tokens=1, completion_tokens=1))
    assert usage.totals() == LLMUsage(prompt_tokens=1, completion_tokens=1)


def test_turn_usage_marked_unreported_is_unknown():
    usage = TurnUsage()
    usage.mark_unreported()
    assert usage.totals() is None


def test_counted_chat_outside_a_turn_only_calls_the_provider():
    result = counted_chat(FakeLLM(), [{'role': 'user', 'content': 'hallo'}])
    assert result.content == '[fake-llm] hallo'
    assert llm_service.current_turn_usage() is None


def test_counted_chat_counts_a_failed_call_as_unreported():
    class _Failing:
        def chat(self, messages, model=None, temperature=None):
            raise LLMError('down', transient=True)

    with counting_turn_usage() as usage:
        with pytest.raises(LLMError):
            counted_chat(_Failing(), [{'role': 'user', 'content': 'x'}])
    assert usage.totals() is None


def test_counted_chat_in_a_thread_with_the_copied_context_reaches_the_turn():
    import contextvars

    with counting_turn_usage() as usage:
        context = contextvars.copy_context()
        worker = threading.Thread(target=context.run, args=(lambda: counted_chat(FakeLLM(), [
            {'role': 'user', 'content': 'eins zwei'},
        ]),))
        worker.start()
        worker.join()
    assert usage.totals() == LLMUsage(prompt_tokens=2, completion_tokens=3)



_MESSAGES = [{'role': 'user', 'content': 'hi'}]


def _stream_lines(*, usage: dict | None, model: str = 'served-model') -> list[str]:
    lines = [
        f'data: {json.dumps({"model": model, "choices": [{"delta": {"content": "Hal"}}]})}',
        f'data: {json.dumps({"model": model, "choices": [{"delta": {"content": "lo"}}]})}',
    ]
    if usage is not None:
        lines.append(f'data: {json.dumps({"model": model, "choices": [], "usage": usage})}')
    lines.append('data: [DONE]')
    return lines


def test_stream_asks_for_usage_and_reads_it_from_the_final_chunk():
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage={'prompt_tokens': 12, 'completion_tokens': 4})))
    result = LLMStreamResult()
    with patch('app.services.llm.httpx.stream', return_value=ctx) as mock_stream:
        deltas = list(_provider().chat_stream(_MESSAGES, result=result))

    assert deltas == ['Hal', 'lo']
    assert mock_stream.call_args.kwargs['json']['stream_options'] == {'include_usage': True}
    assert result.usage == LLMUsage(prompt_tokens=12, completion_tokens=4)
    assert result.model == 'served-model'


def test_stream_without_a_usage_chunk_reports_no_usage():
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage=None)))
    result = LLMStreamResult()
    with patch('app.services.llm.httpx.stream', return_value=ctx):
        assert ''.join(_provider().chat_stream(_MESSAGES, result=result)) == 'Hallo'
    assert result.usage is None
    assert result.model == 'served-model'


def test_stream_usage_switched_off_sends_no_stream_options_and_reports_no_usage(monkeypatch):
    monkeypatch.setattr(settings, 'llm_stream_include_usage', False)
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage={'prompt_tokens': 12, 'completion_tokens': 4})))
    result = LLMStreamResult()
    with patch('app.services.llm.httpx.stream', return_value=ctx) as mock_stream:
        assert ''.join(_provider().chat_stream(_MESSAGES, result=result)) == 'Hallo'
    assert 'stream_options' not in mock_stream.call_args.kwargs['json']
    assert result.usage is None


def test_stream_ignores_a_malformed_usage_chunk():
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage={'prompt_tokens': 'viele'})))
    result = LLMStreamResult()
    with patch('app.services.llm.httpx.stream', return_value=ctx):
        list(_provider().chat_stream(_MESSAGES, result=result))
    assert result.usage is None


def test_iter_chat_stream_adds_the_streamed_usage_to_the_turn():
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage={'prompt_tokens': 12, 'completion_tokens': 4})))
    result = LLMStreamResult()
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.stream', return_value=ctx):
        assert ''.join(iter_chat_stream(_provider(), _MESSAGES, result=result)) == 'Hallo'
    assert usage.totals() == LLMUsage(prompt_tokens=12, completion_tokens=4)
    assert result.model == 'served-model'


def test_iter_chat_stream_with_a_server_that_sends_no_usage_makes_the_turn_unknown():
    ctx = _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage=None)))
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.stream', return_value=ctx):
        list(iter_chat_stream(_provider(), _MESSAGES))
    assert usage.totals() is None


def test_iter_chat_stream_counts_the_fake_llm_like_its_blocking_call():
    blocking = FakeLLM().chat(_MESSAGES).usage
    with counting_turn_usage() as usage:
        list(iter_chat_stream(FakeLLM(), _MESSAGES))
    assert usage.totals() == blocking


def test_iter_chat_stream_of_a_provider_without_a_usage_channel_is_unknown():
    class _Plain:
        def chat_stream(self, messages, model=None, temperature=None):
            yield 'x'

    with counting_turn_usage() as usage:
        assert list(iter_chat_stream(_Plain(), _MESSAGES)) == ['x']
    assert usage.totals() is None


def test_iter_chat_stream_fallback_counts_the_blocking_usage():
    class _ChatOnly:
        def chat(self, messages, model=None, temperature=None):
            return LLMResult(content='x', model='m', usage=LLMUsage(prompt_tokens=3, completion_tokens=1))

    with counting_turn_usage() as usage:
        assert list(iter_chat_stream(_ChatOnly(), _MESSAGES)) == ['x']
    assert usage.totals() == LLMUsage(prompt_tokens=3, completion_tokens=1)


def test_iter_chat_stream_cancelled_midway_is_unknown():
    cancel = threading.Event()
    with counting_turn_usage() as usage:
        for _delta in iter_chat_stream(FakeLLM(), [{'role': 'user', 'content': 'eins zwei drei'}], cancel=cancel):
            cancel.set()
    assert usage.totals() is None


_REPORTED = {'prompt_tokens': 100, 'completion_tokens': 50}


def _chat_ok() -> _LLMResponse:
    return _LLMResponse(200, {'model': 'm', 'choices': [{'message': {'content': 'hi'}}], 'usage': _REPORTED})


def _tool_ok() -> _LLMResponse:
    return _LLMResponse(200, {'model': 'm', 'choices': [{'message': {'content': 'fertig'}}], 'usage': _REPORTED})


@pytest.fixture
def _no_backoff(monkeypatch):
    monkeypatch.setattr('app.services.llm.time.sleep', lambda seconds: None)


@pytest.mark.usefixtures('_no_backoff')
@pytest.mark.parametrize('first', [
    httpx.ReadTimeout('slow'),
    httpx.RemoteProtocolError('server disconnected'),
    _LLMResponse(504, text='gateway timeout'),
    _LLMResponse(500, text='boom'),
])
def test_a_retried_attempt_that_may_have_reached_the_model_makes_the_turn_unknown(first):
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.post', side_effect=[first, _chat_ok()]):
        result = counted_chat(_provider(max_attempts=3), _MESSAGES)
    assert result.usage == LLMUsage(prompt_tokens=100, completion_tokens=50)
    assert usage.totals() is None


@pytest.mark.usefixtures('_no_backoff')
@pytest.mark.parametrize('first', [
    httpx.ConnectError('connection refused'),
    httpx.ConnectTimeout('no route'),
    httpx.PoolTimeout('pool full'),
    _LLMResponse(429, text='slow down'),
])
def test_a_retried_attempt_that_never_reached_the_model_keeps_the_reported_usage(first):
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.post', side_effect=[first, _chat_ok()]):
        counted_chat(_provider(max_attempts=3), _MESSAGES)
    assert usage.totals() == LLMUsage(prompt_tokens=100, completion_tokens=50)


@pytest.mark.usefixtures('_no_backoff')
@pytest.mark.parametrize(('first', 'known'), [
    (httpx.ReadTimeout('slow'), False),
    (_LLMResponse(502, text='bad gateway'), False),
    (httpx.ConnectError('connection refused'), True),
    (_LLMResponse(429, text='slow down'), True),
])
def test_tool_call_retries_count_like_chat_retries(first, known):
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.post', side_effect=[first, _tool_ok()]):
        counted_chat_with_tools(_provider(max_attempts=3), _MESSAGES, tools=[])
    expected = LLMUsage(prompt_tokens=100, completion_tokens=50) if known else None
    assert usage.totals() == expected


def _broken_before_content() -> _FakeStreamCtx:
    def _lines():
        yield f'data: {json.dumps({"choices": [{"delta": {"reasoning_content": "denke"}}]})}'
        raise httpx.RemoteProtocolError('peer closed connection')

    response = _FakeStreamResponse(200)
    response.iter_lines = _lines
    return _FakeStreamCtx(response)


def _stream_ok() -> _FakeStreamCtx:
    return _FakeStreamCtx(_FakeStreamResponse(200, _stream_lines(usage=_REPORTED)))


@pytest.mark.usefixtures('_no_backoff')
@pytest.mark.parametrize('first', [
    _broken_before_content,
    lambda: httpx.ReadTimeout('slow'),
    lambda: _FakeStreamCtx(_FakeStreamResponse(503, text='busy')),
])
def test_a_retried_stream_attempt_that_may_have_reached_the_model_makes_the_turn_unknown(first):
    result = LLMStreamResult()
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.stream', side_effect=[first(), _stream_ok()]):
        assert ''.join(iter_chat_stream(_provider(max_attempts=3), _MESSAGES, result=result)) == 'Hallo'
    assert result.usage == LLMUsage(prompt_tokens=100, completion_tokens=50)
    assert usage.totals() is None


@pytest.mark.usefixtures('_no_backoff')
@pytest.mark.parametrize('first', [
    lambda: httpx.ConnectError('connection refused'),
    lambda: _FakeStreamCtx(_FakeStreamResponse(429, text='slow down')),
])
def test_a_retried_stream_attempt_that_never_reached_the_model_keeps_the_streamed_usage(first):
    with counting_turn_usage() as usage, patch('app.services.llm.httpx.stream', side_effect=[first(), _stream_ok()]):
        assert ''.join(iter_chat_stream(_provider(max_attempts=3), _MESSAGES)) == 'Hallo'
    assert usage.totals() == LLMUsage(prompt_tokens=100, completion_tokens=50)


@pytest.mark.usefixtures('_no_backoff')
def test_a_retried_attempt_outside_a_turn_only_retries():
    with patch('app.services.llm.httpx.post', side_effect=[httpx.ReadTimeout('slow'), _chat_ok()]):
        result = counted_chat(_provider(max_attempts=3), _MESSAGES)
    assert result.usage == LLMUsage(prompt_tokens=100, completion_tokens=50)
    assert llm_service.current_turn_usage() is None



_ROUTER = LLMUsage(prompt_tokens=11, completion_tokens=2)
_REWRITE = LLMUsage(prompt_tokens=7, completion_tokens=3)
_ANSWER = LLMUsage(prompt_tokens=100, completion_tokens=20)
_SUGGEST = LLMUsage(prompt_tokens=50, completion_tokens=5)
_ANSWER_TEXT = 'Die Kündigungsfrist beträgt drei Monate zum Quartalsende [1].'
_HISTORY = [
    {'role': 'user', 'content': 'Ich habe eine Frage zum Arbeitsvertrag.'},
    {'role': 'assistant', 'content': 'Gern, worum geht es?'},
]


def _scripted(monkeypatch, *, suggest_usage: LLMUsage | None = _SUGGEST, stream_usage: bool = True):
    calls: list[str] = []

    def _chat(self, messages, model=None, temperature=None):
        system = messages[0]['content']
        if system == _SUGGESTIONS_SYSTEM_PROMPT:
            calls.append('suggest')
            return LLMResult(content=json.dumps({'follow_ups': ['Gilt das auch in Teilzeit?']}), model='m',
                             usage=suggest_usage)
        if system == _QUERY_REWRITE_SYSTEM_PROMPT:
            calls.append('rewrite')
            return LLMResult(content='Kündigungsfrist Arbeitsvertrag', model='m', usage=_REWRITE)
        if system.startswith('You are an intent classifier'):
            calls.append('router')
            return LLMResult(content='{"intent": "knowledge", "confidence": 0.9}', model='m', usage=_ROUTER)
        calls.append('answer')
        return LLMResult(content=_ANSWER_TEXT, model='m', usage=_ANSWER)

    def _stream(self, messages, model=None, temperature=None, *, result=None):
        calls.append('answer')
        if result is not None and stream_usage:
            result.usage = _ANSWER
        yield from (_ANSWER_TEXT[:20], _ANSWER_TEXT[20:])

    monkeypatch.setattr(FakeLLM, 'chat', _chat)
    monkeypatch.setattr(FakeLLM, 'chat_stream', _stream)
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post', lambda *a, **k: _FakeResponse(200, _search_response(_chunk())),
    )
    bot = real_load_bot('legal-support').model_copy(update={'suggestions': True, 'router_mode': 'llm'})
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: bot)
    return calls


def _sum(*usages: LLMUsage) -> dict:
    return {
        'input_tokens': sum(usage.prompt_tokens for usage in usages),
        'output_tokens': sum(usage.completion_tokens for usage in usages),
    }


def test_blocking_turn_sums_router_rewrite_answer_and_suggestions(monkeypatch):
    calls = _scripted(monkeypatch)

    body = client.post('/internal/chat', json={**_LEGAL_BODY, 'history': _HISTORY}, headers=AUTH_HEADERS).json()

    assert sorted(calls) == ['answer', 'rewrite', 'router', 'suggest']
    assert body['trace']['suggestions'] is not None
    assert body['trace']['usage'] == _sum(_ROUTER, _REWRITE, _ANSWER, _SUGGEST)


def test_streamed_turn_reports_the_sum_on_the_closing_trace_only(monkeypatch):
    calls = _scripted(monkeypatch)

    response = client.post('/internal/chat/stream', json={**_LEGAL_BODY, 'history': _HISTORY}, headers=AUTH_HEADERS)

    events = _parse_sse_events(response.text)
    traces = [event['trace'] for event in events if event['type'] == 'trace']
    assert sorted(calls) == ['answer', 'rewrite', 'router', 'suggest']
    assert traces[0]['usage'] is None
    assert traces[-1]['usage'] == _sum(_ROUTER, _REWRITE, _ANSWER, _SUGGEST)


def test_a_call_without_usage_makes_the_whole_turn_unknown(monkeypatch):
    _scripted(monkeypatch, suggest_usage=None)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()

    assert body['trace']['suggestions'] is not None
    assert body['trace']['usage'] is None


def test_a_failed_side_call_makes_the_whole_turn_unknown(monkeypatch):
    _scripted(monkeypatch)
    original = FakeLLM.chat

    def _chat(self, messages, model=None, temperature=None):
        if messages[0]['content'] == _SUGGESTIONS_SYSTEM_PROMPT:
            raise LLMError('down', transient=True)
        return original(self, messages, model=model, temperature=temperature)

    monkeypatch.setattr(FakeLLM, 'chat', _chat)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()

    assert body['trace']['suggestions'] is None
    assert body['trace']['usage'] is None


def test_a_stream_whose_server_sent_no_usage_makes_the_turn_unknown(monkeypatch):
    _scripted(monkeypatch, stream_usage=False)

    response = client.post('/internal/chat/stream', json=_LEGAL_BODY, headers=AUTH_HEADERS)

    closing = [event['trace'] for event in _parse_sse_events(response.text) if event['type'] == 'trace'][-1]
    assert closing['usage'] is None


def test_a_fixed_reply_without_any_llm_call_costs_zero_tokens(monkeypatch):
    calls = _scripted(monkeypatch)
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post', lambda *a, **k: _FakeResponse(200, _search_response()),
    )
    bot = real_load_bot('legal-support')
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: bot)

    body = client.post('/internal/chat', json=_LEGAL_BODY, headers=AUTH_HEADERS).json()

    assert body['trace']['guard']['reason'] == 'no_context'
    assert calls == []
    assert body['trace']['usage'] == {'input_tokens': 0, 'output_tokens': 0}



_AGENT_ANSWER = LLMUsage(prompt_tokens=100, completion_tokens=20)


def _fixed_answer_usage(monkeypatch):
    original = FakeLLM.chat

    def _chat(self, messages, model=None, temperature=None):
        return replace(original(self, messages, model=model, temperature=temperature), usage=_AGENT_ANSWER)

    monkeypatch.setattr(FakeLLM, 'chat', _chat)


def _tool(content=None, tool_calls=None, *, prompt: int) -> LLMToolResult:
    return LLMToolResult(
        content=content, tool_calls=tool_calls, model='fake-chat',
        usage=LLMUsage(prompt_tokens=prompt, completion_tokens=1),
    )


def _single_agent(tmp_path, monkeypatch):
    from tests import test_chat_agent_turn as agent_tests

    agent_tests._write_bot(tmp_path, monkeypatch)
    agent_tests._script_fake_llm(monkeypatch, [
        _tool(tool_calls=[agent_tests._TOOL_CALL], prompt=5),
        _tool(content=agent_tests._FINAL_ANSWER_JSON, prompt=7),
    ])
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', agent_tests._readable_collections())
    monkeypatch.setattr(
        'app.services.retrieval_client.httpx.post',
        agent_tests._search_post(agent_tests._search_response(agent_tests._chunk())),
    )
    _fixed_answer_usage(monkeypatch)
    return agent_tests._BODY


@pytest.mark.parametrize('route', ['/internal/chat', '/internal/chat/stream'])
def test_single_agent_turn_sums_the_research_loop_and_the_answer(tmp_path, monkeypatch, route):
    body = _single_agent(tmp_path, monkeypatch)

    response = client.post(route, json=body, headers=AUTH_HEADERS)

    if route.endswith('stream'):
        trace = [event['trace'] for event in _parse_sse_events(response.text) if event['type'] == 'trace'][-1]
    else:
        trace = response.json()['trace']
    assert trace['agent']['mode'] == 'single'
    assert trace['usage'] == {'input_tokens': 5 + 7 + 100, 'output_tokens': 1 + 1 + 20}


@pytest.mark.parametrize('route', ['/internal/chat', '/internal/chat/stream'])
def test_multi_agent_turn_sums_planner_subagents_and_answer(tmp_path, monkeypatch, route):
    from tests import test_chat_multi_agent_turn as multi

    multi._write_bot(tmp_path, monkeypatch)
    multi._script_get_llm_calls(monkeypatch, [
        [_tool(tool_calls=multi._RESEARCH_AREA_PLAN, prompt=3)],
        [
            _tool(tool_calls=[ToolCall(id='s1', name='search_knowledge', arguments={'query': 'k'})], prompt=5),
            _tool(content=multi._final_answer_json('Frist 4 Wochen.', 'doc-it', 1), prompt=7),
        ],
        [
            _tool(tool_calls=[ToolCall(id='s2', name='search_knowledge', arguments={'query': 'u'})], prompt=11),
            _tool(content=multi._final_answer_json('Urlaub 30 Tage.', 'doc-hr', 2), prompt=13),
        ],
    ])
    multi._two_collections(monkeypatch, [multi._chunk('doc-it', 1, 'it-docs', 'IT content')])
    _fixed_answer_usage(monkeypatch)

    response = client.post(route, json=multi._BODY, headers=AUTH_HEADERS)

    if route.endswith('stream'):
        trace = [event['trace'] for event in _parse_sse_events(response.text) if event['type'] == 'trace'][-1]
    else:
        trace = response.json()['trace']
    assert trace['agent']['mode'] == 'graph'
    assert trace['usage'] == {'input_tokens': 3 + 5 + 7 + 11 + 13 + 100, 'output_tokens': 5 + 20}


def test_agent_answer_without_usage_makes_the_turn_unknown(tmp_path, monkeypatch):
    body = _single_agent(tmp_path, monkeypatch)
    original = FakeLLM.chat
    monkeypatch.setattr(FakeLLM, 'chat', lambda self, messages, model=None, temperature=None: replace(
        original(self, messages, model=model, temperature=temperature), usage=None,
    ))

    trace = client.post('/internal/chat', json=body, headers=AUTH_HEADERS).json()['trace']

    assert trace['usage'] is None




def _sectioned_usage(world, monkeypatch):  # noqa: F811
    blocking = llm_service.OpenAICompatibleLLM.chat
    streaming = llm_service.OpenAICompatibleLLM.chat_stream

    def chat(self, messages, model=None, temperature=None):
        return replace(blocking(self, messages, model=model, temperature=temperature),
                       usage=LLMUsage(prompt_tokens=10, completion_tokens=1))

    def chat_stream(self, messages, model=None, temperature=None, cancel=None, result=None):
        yield from streaming(self, messages, model=model, temperature=temperature, cancel=cancel)
        if result is not None:
            result.usage = LLMUsage(prompt_tokens=10, completion_tokens=1)

    monkeypatch.setattr(llm_service.OpenAICompatibleLLM, 'chat', chat)
    monkeypatch.setattr(llm_service.OpenAICompatibleLLM, 'chat_stream', chat_stream)


def test_an_answer_in_sections_sums_every_section(world, monkeypatch):  # noqa: F811
    _sectioned_usage(world, monkeypatch)

    response = chat_module.handle_chat(_ask())

    assert len(response.trace.sections) == 2
    assert len(world.calls) == 2
    assert response.trace.usage.model_dump() == {'input_tokens': 20, 'output_tokens': 2}


def test_a_streamed_answer_in_sections_sums_every_section_on_the_closing_trace(world, monkeypatch):  # noqa: F811
    _sectioned_usage(world, monkeypatch)

    events = list(chat_module.handle_chat_stream(_ask()))

    traces = [event.trace for event in events if event.type == 'trace']
    assert len(world.calls) == 2
    assert traces[0].usage is None
    assert traces[-1].usage.model_dump() == {'input_tokens': 20, 'output_tokens': 2}


def test_a_failed_section_makes_the_answer_unknown(world, monkeypatch):  # noqa: F811
    _sectioned_usage(world, monkeypatch)
    world.failing = {'https://tier.example'}

    response = chat_module.handle_chat(_ask())

    assert [section.failed for section in response.trace.sections] == [False, True]
    assert response.trace.usage is None


@pytest.mark.parametrize('streaming', [False, True])
def test_an_n8n_flow_has_no_known_usage(n8n_world, streaming):  # noqa: F811
    request = _ask()
    if streaming:
        trace = [event for event in chat_module.handle_chat_stream(request) if event.type == 'trace'][-1].trace
    else:
        trace = chat_module.handle_chat(request).trace
    assert n8n_world.flows
    assert trace.usage is None


def test_n8n_small_talk_without_a_flow_costs_zero_tokens(n8n_world):  # noqa: F811
    trace = chat_module.handle_chat(_ask('Hallo')).trace
    assert n8n_world.flows == []
    assert trace.usage.model_dump() == {'input_tokens': 0, 'output_tokens': 0}




def _version_of_turn(route: str = '/internal/chat') -> str | None:
    response = client.post(route, json=_LEGAL_BODY, headers=AUTH_HEADERS)
    if route.endswith('stream'):
        traces = [event['trace'] for event in _parse_sse_events(response.text) if event['type'] == 'trace']
        assert traces[0]['bot_version'] == traces[-1]['bot_version']
        return traces[-1]['bot_version']
    return response.json()['trace']['bot_version']


def test_bot_version_is_stable_for_the_same_config(monkeypatch):
    _scripted(monkeypatch)
    bot = real_load_bot('legal-support')
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: bot)

    first = _version_of_turn()

    assert _VERSION.match(first)
    assert _version_of_turn() == first
    assert _version_of_turn('/internal/chat/stream') == first
    assert first == bot_version(real_load_bot('legal-support'))


def test_bot_version_changes_with_any_config_change(monkeypatch):
    bot = real_load_bot('legal-support')
    changed = [
        bot.model_copy(update={'system_prompt': bot.system_prompt + ' '}),
        bot.model_copy(update={'retrieval': bot.retrieval.model_copy(update={'top_k': 21})}),
        bot.model_copy(update={'model': bot.model.model_copy(update={'temperature': 0.3})}),
        bot.model_copy(update={'guard': bot.guard.model_copy(update={'require_sources': False})}),
        bot.model_copy(update={'suggestions': True}),
    ]
    versions = {bot_version(candidate) for candidate in changed}
    assert bot_version(bot) not in versions
    assert len(versions) == len(changed)

    _scripted(monkeypatch)
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: changed[0])
    assert _version_of_turn() == bot_version(changed[0])


def test_bot_version_is_the_same_for_every_caller(monkeypatch):
    bot = real_load_bot('legal-support')
    monkeypatch.setattr(chat_module, 'load_bot', lambda bot_id: bot)
    monkeypatch.setattr(chat_module, 'fetch_glossary', lambda *_: [])
    monkeypatch.setattr('app.services.retrieval_client.httpx.get', lambda *a, **k: _readable_collections_response())
    contexts = [
        chat_module._prepare_context(ChatRequest(**{**_LEGAL_BODY, 'user': user}), streaming=False)[0]
        for user in (
            {'id': 'u-1', 'team': 'PLATZHALTER-team-id-legal'},
            {
                'id': 'wti-1', 'kind': 'technical', 'allowed_bots': ['legal-support'],
                'allowed_collections': ['vertraege'],
            },
        )
    ]
    assert contexts[0].bot.retrieval.include_uncollected != contexts[1].bot.retrieval.include_uncollected
    assert contexts[0].bot_version == contexts[1].bot_version == bot_version(bot)


_MANAGED = {
    'id': 'managed-version', 'name': 'Verwaltet', 'description': None, 'kind': 'llm', 'enabled': True,
    'system_prompt': 'Du antwortest knapp.', 'temperature': 0.2, 'retrieval_enabled': True,
    'collections': ['vertraege'], 'rerank': True, 'memory': True, 'teams': [], 'public': True,
}


def test_bot_version_is_the_same_for_a_yaml_bot_and_a_managed_bot_with_identical_config(tmp_path, monkeypatch):
    managed = botconfig._managed_bot(dict(_MANAGED))
    (tmp_path / 'managed-version.yaml').write_text(
        yaml.safe_dump(managed.model_dump(mode='json', exclude_none=True)), encoding='utf-8',
    )
    monkeypatch.setattr(settings, 'bots_dir', str(tmp_path))
    monkeypatch.setattr(botconfig, 'fetch_managed_bots', lambda: None)
    [from_yaml] = list_bots()

    assert from_yaml == managed
    assert bot_version(from_yaml) == bot_version(managed)

    monkeypatch.setattr(botconfig, 'fetch_managed_bots', lambda: [dict(_MANAGED, temperature=0.4)])
    [overridden] = list_bots()
    assert bot_version(overridden) != bot_version(from_yaml)


def test_bot_version_hides_the_n8n_token_but_follows_everything_else():
    bot = BotConfig.model_validate({
        'id': 'flow', 'name': 'Flow', 'system_prompt': 'x', 'model': {'provider': 'n8n', 'model': 'flow'},
        'retrieval': {'enabled': False},
        'n8n': {'webhook_url': 'https://n8n.example/webhook/x', 'auth_token': 'geheim-1'},
    })
    rotated = bot.model_copy(update={'n8n': bot.n8n.model_copy(update={'auth_token': SecretStr('geheim-2')})})
    moved = bot.model_copy(update={'n8n': bot.n8n.model_copy(update={'webhook_url': 'https://n8n.example/webhook/y'})})
    assert bot_version(rotated) == bot_version(bot)
    assert bot_version(moved) != bot_version(bot)


def test_direct_run_without_a_turn_reports_no_usage(monkeypatch):
    _scripted(monkeypatch)
    response = chat_module.run_turn(ChatRequest(**_LEGAL_BODY), chat_module.TurnScope())
    assert response.trace.usage is None
    assert _VERSION.match(response.trace.bot_version)
