import asyncio
import gc
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from sqlalchemy import select

from app.cli import main as cli_main
from app.core.config import Settings, quality_export_config_problem, settings
from app.main import app
from app.models.models import Conversation, Message, MessageRole, QualityEventOutbox
from app.services import answer_events, quality_event_relay, runtime_client
from tests.conftest import auth_headers, client, make_user_with_token

CONTRACTS_DIR = Path(__file__).resolve().parents[4] / 'contracts' / 'events'
SCHEMA = json.loads((CONTRACTS_DIR / 'quality-event.v1.schema.json').read_text(encoding='utf-8'))
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
ENDPOINT = 'https://pulse.test/v1/events'

HITS = [
    {
        'rank': 1,
        'document_id': 'd1',
        'chunk_id': 11,
        'source_job_id': 'job-1',
        'collection': 'hr',
        'document_version': 3,
        'language': 'de',
        'document_type': 'policy',
        'tags': ['urlaub'],
        'classification': 'intern',
        'scores': {'vector': 0.5, 'fulltext': None, 'rrf': 0.03, 'rerank': 0.91},
        'used': True,
        'lineage_id': 'lin-1',
        'citation_id': 'cit-1',
    },
    {
        'rank': 2,
        'document_id': 'd2',
        'chunk_id': 12,
        'source_job_id': 'job-2',
        'collection': 'hr',
        'document_version': 1,
        'language': 'en',
        'document_type': 'faq',
        'scores': {'vector': 0.4, 'fulltext': 0.2, 'rrf': 0.02, 'rerank': None},
        'used': False,
    },
]
TRACE = {
    'intent': 'knowledge',
    'model': 'model-a',
    'guard': None,
    'timings_ms': {'total_ms': 10.0},
    'retrieval': {
        'candidates': 2,
        'used': 1,
        'collections': ['hr'],
        'hits': HITS,
        'search': {'rerank_model': 'reranker-a', 'rerank_error': False, 'index_version': 'idx-7'},
    },
    'content_spaces': ['hr'],
}
SOURCES = [{'document_id': 'd1', 'chunk_id': 11, 'ref': 1, 'uncited': False, 'collection': 'hr'}]


@pytest.fixture
def export(monkeypatch):
    monkeypatch.setattr(settings, 'quality_export_enabled', True)
    monkeypatch.setattr(settings, 'quality_export_endpoint', ENDPOINT)
    monkeypatch.setattr(settings, 'quality_export_token', 'pulse-token')
    monkeypatch.setattr(settings, 'quality_export_tenant_id', 'tenant-1')
    monkeypatch.setattr(settings, 'quality_export_installation_id', 'installation-1')
    monkeypatch.setattr(settings, 'quality_export_collections', ['hr', '__none__'])
    monkeypatch.setattr(settings, 'quality_export_metadata_allowlist', ['language', 'tags'])
    monkeypatch.setattr(answer_events, 'counters', {'lost': 0, 'dropped': 0, 'isolated': 0})
    quality_event_relay.resume()
    yield
    quality_event_relay.resume()


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(runtime_client, 'conversation_title', lambda **kwargs: 'Titel')

    class _Runtime:
        trace: dict = TRACE
        sources: list = SOURCES

        def blocking(self, trace=None, sources=None):
            result = {'answer': 'Antwort', 'sources': sources or self.sources, 'trace': trace or self.trace}
            monkeypatch.setattr(runtime_client, 'chat', lambda **kwargs: result)

        def stream(self, events):
            monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: iter(events))

        def failing(self, exc, *, stream=False):
            def raise_(**kwargs):
                raise exc

            monkeypatch.setattr(runtime_client, 'chat_stream' if stream else 'chat', raise_)

    return _Runtime()


def _stream_events(trace=TRACE, sources=SOURCES):
    return [
        {'type': 'trace', 'trace': {'intent': 'knowledge'}},
        {'type': 'delta', 'text': 'Ant'},
        {'type': 'delta', 'text': 'wort'},
        {'type': 'trace', 'trace': trace},
        {'type': 'sources', 'sources': sources},
        {'type': 'done'},
    ]


def _token(db_session, username='quality-user') -> str:
    _, token = make_user_with_token(db_session, username=username)
    db_session.commit()
    return token


def _rows(db_session, event_name=None) -> list[QualityEventOutbox]:
    db_session.commit()
    query = select(QualityEventOutbox).order_by(QualityEventOutbox.created_at)
    if event_name is not None:
        query = query.where(QualityEventOutbox.event_name == event_name)
    return list(db_session.scalars(query.execution_options(populate_existing=True)))


def _payloads(db_session, event_name=None) -> list[dict]:
    return [row.payload for row in _rows(db_session, event_name)]


def _assert_valid(payload: dict) -> None:
    errors = sorted(VALIDATOR.iter_errors(payload), key=lambda error: list(error.path))
    assert not errors, [error.message for error in errors]


def _chat(token, **extra):
    return client.post('/v1/chat', json={'bot_id': 'hr-bot', 'message': 'Frage', **extra}, headers=auth_headers(token))


def _sse(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.split('\n') if line.startswith('data: {')]


# --- contract fixtures -------------------------------------------------------


@pytest.mark.parametrize('path', sorted((CONTRACTS_DIR / 'fixtures' / 'quality' / 'valid').glob('*.json')), ids=str)
def test_valid_contract_fixtures_validate(path):
    _assert_valid(json.loads(path.read_text(encoding='utf-8')))


@pytest.mark.parametrize('path', sorted((CONTRACTS_DIR / 'fixtures' / 'quality' / 'invalid').glob('*.json')), ids=str)
def test_invalid_contract_fixtures_are_rejected(path):
    assert list(VALIDATOR.iter_errors(json.loads(path.read_text(encoding='utf-8'))))


# --- answer_id ---------------------------------------------------------------


def test_chat_returns_and_persists_the_answer_id(db_session, runtime):
    token = _token(db_session)
    runtime.blocking()

    response = _chat(token)

    assert response.status_code == 200
    body = response.json()
    message = db_session.get(Message, body['message_id'])
    assert body['answer_id'] == str(message.answer_id)


def test_every_answer_gets_its_own_answer_id(db_session, runtime):
    token = _token(db_session)
    runtime.blocking()

    first = _chat(token).json()
    second = _chat(token, conversation_id=first['conversation_id']).json()

    assert first['answer_id'] != second['answer_id']


def test_chat_stream_done_carries_the_answer_id(db_session, runtime):
    token = _token(db_session)
    runtime.stream(_stream_events())

    response = client.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))

    done = next(event for event in _sse(response) if event['type'] == 'done')
    message = db_session.get(Message, done['message_id'])
    assert done['answer_id'] == str(message.answer_id)


@pytest.mark.parametrize('stream', [False, True])
def test_chat_completions_send_the_answer_id_header_only(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.blocking()
    runtime.stream(_stream_events())

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': stream},
        headers=auth_headers(token),
    )

    assert response.status_code == 200
    answer_id = response.headers['x-weave-answer-id']
    assert str(uuid.UUID(answer_id)) == answer_id
    assert answer_id not in response.text
    [payload] = _payloads(db_session, answer_events.ANSWER_COMPLETED)
    assert payload['answer_id'] == answer_id
    assert payload['data']['channel'] == ('openai_stream' if stream else 'openai')
    _assert_valid(payload)


# --- answer.completed --------------------------------------------------------


def test_blocking_chat_queues_a_valid_completed_event(db_session, runtime, export):
    token = _token(db_session)
    runtime.blocking()

    body = _chat(token).json()

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert payload['event_name'] == 'weave.answer.completed'
    assert payload['answer_id'] == body['answer_id']
    assert payload['schema_version'] == '1.0'
    assert payload['occurred_at'].endswith('Z')
    assert (payload['tenant_id'], payload['installation_id']) == ('tenant-1', 'installation-1')
    assert (payload['purpose'], payload['profile']) == ('production', 'quality')
    assert 'run_id' not in payload and 'query_id' not in payload
    assert payload['collection_scope'] == ['hr']
    data = payload['data']
    assert data['channel'] == 'chat'
    assert data['bot_id'] == 'hr-bot'
    assert data['model'] == 'model-a'
    assert data['index_version'] == 'idx-7'
    assert data['outcome'] == 'answered'
    assert data['guard_reason'] is None
    assert isinstance(data['duration_ms'], int) and data['duration_ms'] >= 0
    assert data['ttft_ms'] is None
    assert data['bot_version'] is None and data['input_tokens'] is None and data['output_tokens'] is None
    assert data['retrieval'] == {'result_count': 2, 'scorer': 'reranker-a'}
    first, second = data['sources']
    assert first == {
        'lineage_id': 'lin-1',
        'source_job_id': 'job-1',
        'document_version': '3',
        'citation_id': 'cit-1',
        'collection': 'hr',
        'rank': 1,
        'score_type': 'rerank',
        'score': 0.91,
        'used': True,
        'cited': True,
        'metadata': {'language': 'de', 'tags': ['urlaub']},
    }
    assert second['lineage_id'] is None and second['citation_id'] is None
    assert (second['score_type'], second['score']) == ('rrf', 0.02)
    assert (second['used'], second['cited']) == (False, False)
    assert second['metadata'] == {'language': 'en'}
    assert 'content' not in data


def test_stream_completed_event_has_ttft_and_the_closing_trace(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream(_stream_events())

    client.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    data = payload['data']
    assert data['channel'] == 'chat_stream'
    assert isinstance(data['ttft_ms'], int) and 0 <= data['ttft_ms'] <= data['duration_ms']
    assert len(data['sources']) == 2


USAGE_TRACE = {**TRACE, 'usage': {'input_tokens': 1234, 'output_tokens': 56}, 'bot_version': 'cfg-0123456789abcdef'}


def test_blocking_chat_exports_token_totals_and_bot_version(db_session, runtime, export):
    token = _token(db_session)
    runtime.blocking(trace=USAGE_TRACE)

    _chat(token)

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    data = payload['data']
    assert (data['input_tokens'], data['output_tokens']) == (1234, 56)
    assert data['bot_version'] == 'cfg-0123456789abcdef'


def test_stream_exports_the_usage_of_the_closing_trace(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream(_stream_events(trace=USAGE_TRACE))

    client.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    data = payload['data']
    assert (data['input_tokens'], data['output_tokens'], data['bot_version']) == (1234, 56, 'cfg-0123456789abcdef')


@pytest.mark.parametrize('stream', [False, True])
def test_chat_completions_export_token_totals_and_bot_version(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.blocking(trace=USAGE_TRACE)
    runtime.stream(_stream_events(trace=USAGE_TRACE))

    client.post(
        '/v1/chat/completions',
        json={'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': stream},
        headers=auth_headers(token),
    )

    [payload] = _payloads(db_session, answer_events.ANSWER_COMPLETED)
    _assert_valid(payload)
    data = payload['data']
    assert (data['input_tokens'], data['output_tokens'], data['bot_version']) == (1234, 56, 'cfg-0123456789abcdef')


@pytest.mark.parametrize(
    'usage',
    [
        None,
        {},
        {'input_tokens': 10},
        {'input_tokens': 10, 'output_tokens': None},
        {'input_tokens': -1, 'output_tokens': 2},
        {'input_tokens': True, 'output_tokens': 2},
        {'input_tokens': '10', 'output_tokens': 2},
        {'input_tokens': 1.5, 'output_tokens': 2},
        'viele',
    ],
)
def test_unknown_or_partial_usage_exports_no_token_counts(usage):
    data = answer_events.answer_completed_data(
        channel='chat', bot_id='hr-bot', trace={**TRACE, 'usage': usage}, sources=SOURCES,
        duration_ms=1.0, ttft_ms=None,
    )
    assert (data['input_tokens'], data['output_tokens']) == (None, None)


def test_zero_usage_of_a_turn_without_llm_call_is_exported_as_zero():
    data = answer_events.answer_completed_data(
        channel='chat', bot_id='hr-bot', trace={**TRACE, 'usage': {'input_tokens': 0, 'output_tokens': 0}},
        sources=SOURCES, duration_ms=1.0, ttft_ms=None,
    )
    assert (data['input_tokens'], data['output_tokens']) == (0, 0)


@pytest.mark.parametrize('bot_version', [None, '', True, ['cfg-1'], 'x' * 501])
def test_an_unusable_bot_version_is_exported_as_null(bot_version):
    data = answer_events.answer_completed_data(
        channel='chat', bot_id='hr-bot', trace={**TRACE, 'bot_version': bot_version}, sources=SOURCES,
        duration_ms=1.0, ttft_ms=None,
    )
    assert data['bot_version'] is None


def test_runtime_cited_flag_and_unknown_paths_win_over_the_source_list(db_session, runtime, export):
    token = _token(db_session)
    agent_trace = {
        **TRACE,
        'agent': {'mode': 'single'},
        'retrieval': {**TRACE['retrieval'], 'hits': [{**HITS[0]}, {**HITS[1], 'cited': True}]},
    }
    runtime.blocking(trace=agent_trace)

    _chat(token)

    first, second = _payloads(db_session)[0]['data']['sources']
    assert (first['used'], first['cited']) == (None, None)
    assert (second['used'], second['cited']) == (None, True)


@pytest.mark.parametrize(
    'trace, expected',
    [
        ({'intent': 'knowledge', 'guard': None}, 'answered'),
        ({'intent': 'conversational', 'guard': None}, 'answered'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'blocked_topic'}}, 'refused'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'clarify'}}, 'clarify'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'intake'}}, 'clarify'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'no_context'}}, 'no_context'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'no_collections'}}, 'no_context'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'filter_excluded_all'}}, 'other'),
        ({'intent': 'knowledge', 'guard': {'triggered': True, 'reason': 'something_new'}}, 'other'),
        ({'intent': 'document', 'guard': None, 'retrieval': None}, 'other'),
        ({'intent': 'action', 'guard': None, 'retrieval': None}, 'other'),
        ({'intent': 'complex', 'guard': None, 'retrieval': None}, 'other'),
        ({'intent': 'complex', 'guard': None, 'retrieval': {'hits': []}}, 'answered'),
        ({'guard': None}, 'other'),
        ({'intent': 'knowledge', 'outcome': 'clarify', 'guard': None}, 'clarify'),
        ({'intent': 'knowledge', 'outcome': 'bogus', 'guard': None}, 'answered'),
        (None, 'other'),
    ],
)
def test_outcome_mapping(trace, expected):
    assert answer_events.outcome(trace) == expected


def test_section_models_collapse_to_null_when_they_differ():
    sections = {'sections': [{'model': 'a'}, {'model': 'b'}], 'model': 'a'}
    same = {'sections': [{'model': 'a'}, {'model': 'a'}], 'model': None}
    assert answer_events._model(sections) is None
    assert answer_events._model(same) == 'a'


def test_collection_scope_covers_context_hits_and_the_no_collection_sentinel():
    trace = {
        'content_spaces': ['hr', '__none__'],
        'retrieval': {'collections': ['hr', 'it'], 'hits': [{'collection': 'legal'}, {'collection': None}]},
    }
    assert answer_events.collection_scope(trace, [{'collection': 'it'}]) == ['hr', '__none__', 'legal', 'it']
    assert answer_events.collection_scope({'retrieval': {'collections': ['hr', 'it'], 'hits': []}}) == ['hr', 'it']
    assert answer_events.collection_scope({'intent': 'conversational', 'retrieval': None}) == []


def test_an_answer_touching_an_unlisted_collection_is_not_exported(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    monkeypatch.setattr(settings, 'quality_export_collections', ['it'])
    runtime.blocking()

    assert _chat(token).status_code == 200

    assert _payloads(db_session) == []


def test_nothing_is_queued_while_export_is_disabled(db_session, runtime):
    token = _token(db_session)
    runtime.blocking()

    body = _chat(token).json()
    client.put(f"/v1/messages/{body['message_id']}/feedback", json={'rating': 'helpful'}, headers=auth_headers(token))

    assert _payloads(db_session) == []
    assert body['answer_id'] is not None


def test_a_failed_enqueue_keeps_the_answer_and_counts_the_loss(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    runtime.blocking()

    def broken(*args, **kwargs):
        raise RuntimeError('outbox down')

    monkeypatch.setattr(answer_events, 'enqueue', broken)

    response = _chat(token)

    assert response.status_code == 200
    assert db_session.get(Message, response.json()['message_id']) is not None
    assert answer_events.counters['lost'] == 1


# --- answer.failed / answer.cancelled ----------------------------------------


@pytest.mark.parametrize(
    'exc, code',
    [
        (runtime_client.RuntimeUnavailable('Weave-Runtime unreachable'), 'runtime_unavailable'),
        (runtime_client.RuntimeUnavailable('HTTP 502', status_code=502), 'runtime_unavailable'),
        (runtime_client.RuntimeUnavailable('HTTP 500', status_code=500, code='neu', stage='neu'), 'runtime_unavailable'),
        (runtime_client.RuntimeRejected('rejected', status_code=403, detail='bot not permitted'), 'runtime_rejected'),
    ],
)
@pytest.mark.parametrize('stream', [False, True])
def test_a_runtime_failure_before_the_answer_queues_failed(db_session, runtime, export, exc, code, stream):
    token = _token(db_session)
    runtime.failing(exc, stream=stream)

    path = '/v1/chat/stream' if stream else '/v1/chat'
    response = client.post(path, json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))

    assert response.status_code >= 400
    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert payload['event_name'] == 'weave.answer.failed'
    assert payload['collection_scope'] == ['hr', '__none__']
    assert response.headers['x-weave-answer-id'] == payload['answer_id']
    assert response.headers['x-conversation-id']
    assert payload['data'] == {
        'channel': 'chat_stream' if stream else 'chat',
        'bot_id': 'hr-bot',
        'duration_ms': payload['data']['duration_ms'],
        'error_code': code,
        'stage': 'unknown',
    }
    assert 'detail' not in json.dumps(payload) and 'unreachable' not in json.dumps(payload)


@pytest.mark.parametrize('status_code, code, stage', [
    (500, 'llm_unavailable', 'generation'), (500, 'llm_failed', 'generation'), (503, 'internal', 'retrieval'),
])
@pytest.mark.parametrize('path, channel', [
    ('/v1/chat', 'chat'), ('/v1/chat/stream', 'chat_stream'),
    ('/v1/chat/completions', 'openai'), ('/v1/chat/completions', 'openai_stream'),
])
def test_a_failure_the_runtime_names_is_exported_with_its_code_and_stage(
    db_session, export, monkeypatch, status_code, code, stage, path, channel
):
    token = _token(db_session)
    answer = httpx.Response(status_code, json={'detail': 'geheim', 'code': code, 'stage': stage})
    monkeypatch.setattr(
        runtime_client, '_client',
        lambda **_kwargs: httpx.Client(transport=httpx.MockTransport(lambda _request: answer), base_url='http://runtime'),
    )
    body = {'bot_id': 'hr-bot', 'message': 'Frage'} if channel.startswith('chat') else {
        'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': channel == 'openai_stream',
    }

    response = client.post(path, json=body, headers=auth_headers(token))

    assert response.status_code == 502
    assert 'geheim' not in response.text
    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert payload['data']['channel'] == channel
    assert (payload['data']['error_code'], payload['data']['stage']) == (code, stage)


@pytest.mark.parametrize('stream', [False, True])
def test_an_unknown_bot_queues_nothing_and_sends_no_answer_id(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeRejected('rejected', status_code=404, detail='unknown bot'), stream=stream)

    path = '/v1/chat/stream' if stream else '/v1/chat'
    response = client.post(
        path, json={'bot_id': 'Max Mustermann hat Krebs', 'message': 'Frage'}, headers=auth_headers(token)
    )

    assert response.status_code == 404
    assert 'x-weave-answer-id' not in response.headers
    assert response.headers['x-conversation-id']
    assert _payloads(db_session) == []


@pytest.mark.parametrize('stream', [False, True])
def test_a_failure_before_any_trace_is_scoped_to_the_requested_collections(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeUnavailable('down'), stream=stream)

    path = '/v1/chat/stream' if stream else '/v1/chat'
    client.post(
        path, json={'bot_id': 'hr-bot', 'message': 'Frage', 'collections': ['hr', 'hr']}, headers=auth_headers(token)
    )

    [payload] = _payloads(db_session)
    assert payload['collection_scope'] == ['hr']


def test_a_failure_whose_requested_collections_are_not_allowlisted_is_not_exported(db_session, runtime, export):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeUnavailable('down'))

    _chat(token, collections=['hr', 'hr-private'])

    assert _payloads(db_session) == []


def test_a_stream_error_before_the_closing_trace_uses_the_authorised_scope(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream([{'type': 'trace', 'trace': {'intent': 'knowledge'}}, {'type': 'error', 'detail': 'x'}])

    payload, _events = _stream_failure(db_session, token)

    assert payload['collection_scope'] == ['hr', '__none__']


@pytest.mark.parametrize('collections, expected', [
    (None, ['faq', '__none__', 'hr-private']),
    (['faq', 'other'], ['faq']),
    ([], []),
])
def test_authorised_scope_of_a_technical_identity_is_its_grant(export, collections, expected):
    user = SimpleNamespace(technical=SimpleNamespace(allowed_collections=['faq', '__none__', 'faq', 'hr-private']))

    assert answer_events.authorised_scope(user, collections) == expected


@pytest.mark.parametrize('collections, expected', [
    (None, ['hr', '__none__']),
    (['hr-private', 'hr', 'hr-private'], ['hr-private', 'hr']),
    ([], []),
])
def test_authorised_scope_of_a_person_is_the_filter_or_the_export_allowlist(export, collections, expected):
    assert answer_events.authorised_scope(SimpleNamespace(technical=None), collections) == expected


def test_a_runtime_timeout_is_reported_as_timeout(db_session, runtime, export):
    token = _token(db_session)
    exc = runtime_client.RuntimeUnavailable('Weave-Runtime unreachable')
    exc.__cause__ = httpx.ReadTimeout('read timed out')
    runtime.failing(exc)

    _chat(token)

    assert _payloads(db_session)[0]['data']['error_code'] == 'timeout'


def _stream_failure(db_session, token) -> tuple[dict, list[dict]]:
    response = client.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))
    assert response.status_code == 200
    payloads = _payloads(db_session)
    assert len(payloads) == 1
    _assert_valid(payloads[0])
    return payloads[0], _sse(response)


def test_an_upstream_error_event_queues_failed_with_its_code(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream(
        [
            {'type': 'trace', 'trace': TRACE},
            {'type': 'delta', 'text': 'Ant'},
            {'type': 'error', 'detail': 'LLM kaputt', 'code': 'llm_unavailable', 'stage': 'generation'},
        ]
    )

    payload, _events = _stream_failure(db_session, token)

    assert payload['event_name'] == 'weave.answer.failed'
    assert (payload['data']['error_code'], payload['data']['stage']) == ('llm_unavailable', 'generation')
    assert payload['collection_scope'] == ['hr']


def test_an_upstream_error_event_without_code_is_llm_failed(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream([{'type': 'trace', 'trace': {}}, {'type': 'error', 'detail': 'x', 'code': 'made_up'}])

    payload, _events = _stream_failure(db_session, token)

    assert (payload['data']['error_code'], payload['data']['stage']) == ('llm_failed', 'generation')


def test_a_broken_upstream_stream_queues_failed(db_session, export, monkeypatch):
    token = _token(db_session)

    def broken(**kwargs):
        yield {'type': 'trace', 'trace': {}}
        yield {'type': 'delta', 'text': 'Ant'}
        raise runtime_client.RuntimeUnavailable('Weave-Runtime stream aborted')

    monkeypatch.setattr(runtime_client, 'chat_stream', broken)

    payload, events = _stream_failure(db_session, token)

    assert (payload['data']['error_code'], payload['data']['stage']) == ('upstream_interrupted', 'stream')
    assert events[-1]['type'] == 'error'


def test_a_silently_ended_upstream_stream_queues_failed(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream([{'type': 'trace', 'trace': {}}, {'type': 'delta', 'text': 'Ant'}])

    payload, _events = _stream_failure(db_session, token)

    assert (payload['data']['error_code'], payload['data']['stage']) == ('upstream_interrupted', 'stream')


def test_a_failed_persistence_queues_failed_instead_of_completed(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    runtime.blocking()
    from app.services import conversations as conversations_service

    real_append = conversations_service.append_message

    def append(db, conversation, *, role, **kwargs):
        if role == MessageRole.ASSISTANT:
            raise RuntimeError('disk full')
        return real_append(db, conversation, role=role, **kwargs)

    monkeypatch.setattr(conversations_service, 'append_message', append)

    with pytest.raises(RuntimeError):
        _chat(token)

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert (payload['data']['error_code'], payload['data']['stage']) == ('internal', 'persistence')


@pytest.mark.parametrize('stream', [False, True])
def test_openai_failures_queue_failed(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeUnavailable('down'), stream=stream)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': stream},
        headers=auth_headers(token),
    )

    assert response.status_code == 502
    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert payload['data']['channel'] == ('openai_stream' if stream else 'openai')
    assert response.headers['x-weave-answer-id'] == payload['answer_id']
    assert payload['collection_scope'] == ['hr', '__none__']


@pytest.mark.parametrize('stream', [False, True])
def test_openai_unknown_model_queues_nothing_and_sends_no_answer_id(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeRejected('rejected', status_code=404, detail='unknown bot'), stream=stream)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'Max Mustermann hat Krebs', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': stream},
        headers=auth_headers(token),
    )

    assert response.status_code == 404
    assert 'x-weave-answer-id' not in response.headers
    assert _payloads(db_session) == []


@pytest.mark.parametrize('stream', [False, True])
def test_a_bot_id_longer_than_an_opaque_id_is_never_queued(db_session, runtime, export, stream):
    token = _token(db_session)
    runtime.failing(runtime_client.RuntimeUnavailable('down'), stream=stream)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'y' * 250, 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': stream},
        headers=auth_headers(token),
    )

    assert response.status_code == 502
    assert _payloads(db_session) == []
    assert answer_events.counters['lost'] == 1


@pytest.mark.parametrize('bot_id', ['', 'b' * 201, None])
def test_record_drops_events_whose_bot_id_is_not_an_opaque_id(db_session, export, bot_id):
    recorded = answer_events.record_answer_failed(
        db_session, answer_id=uuid.uuid4(), channel='chat', bot_id=bot_id, duration_ms=1, error_code='internal',
        stage='unknown',
    )

    assert recorded is False
    assert _payloads(db_session) == []
    assert answer_events.counters['lost'] == 1


def test_a_bot_id_of_exactly_the_opaque_id_limit_is_queued(db_session, export):
    assert answer_events.record_answer_failed(
        db_session, answer_id=uuid.uuid4(), channel='chat', bot_id='b' * 200, duration_ms=1, error_code='internal',
        stage='unknown',
    )
    [payload] = _payloads(db_session)
    _assert_valid(payload)


def test_openai_stream_error_event_queues_failed(db_session, runtime, export):
    token = _token(db_session)
    runtime.stream([{'type': 'trace', 'trace': TRACE}, {'type': 'error', 'detail': 'x', 'stage': 'retrieval'}])

    client.post(
        '/v1/chat/completions',
        json={'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': True},
        headers=auth_headers(token),
    )

    [payload] = _payloads(db_session)
    assert (payload['data']['error_code'], payload['data']['stage']) == ('llm_failed', 'retrieval')


def _disconnecting_request(path: str, body: dict, token: str, marker: bytes | None) -> list[dict]:
    raw = json.dumps(body).encode()

    async def run() -> list[dict]:
        sent: list[dict] = []
        marker_sent = asyncio.Event()
        request_read = False

        async def receive() -> dict:
            nonlocal request_read
            if not request_read:
                request_read = True
                return {'type': 'http.request', 'body': raw, 'more_body': False}
            if marker is not None:
                await marker_sent.wait()
            return {'type': 'http.disconnect'}

        async def send(message: dict) -> None:
            sent.append(message)
            if message['type'] == 'http.response.body' and marker is not None and marker in message.get('body', b''):
                marker_sent.set()

        scope = {
            'type': 'http',
            'asgi': {'version': '3.0', 'spec_version': '2.3'},
            'http_version': '1.1',
            'method': 'POST',
            'scheme': 'http',
            'path': path,
            'raw_path': path.encode(),
            'query_string': b'',
            'root_path': '',
            'headers': [
                (b'host', b'testserver'),
                (b'content-type', b'application/json'),
                (b'content-length', str(len(raw)).encode()),
                (b'authorization', f'Bearer {token}'.encode()),
            ],
            'client': ('127.0.0.1', 50000),
            'server': ('testserver', 80),
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=10)
        return sent

    return asyncio.run(run())


def _wait_for_rows(db_session, event_name, timeout=5.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payloads = _payloads(db_session, event_name)
        if payloads:
            return payloads
        time.sleep(0.05)
    return []


@pytest.mark.parametrize('path, body, channel', [
    ('/v1/chat/stream', {'bot_id': 'hr-bot', 'message': 'Frage'}, 'chat_stream'),
    (
        '/v1/chat/completions',
        {'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': True},
        'openai_stream',
    ),
])
def test_a_client_disconnect_mid_stream_queues_cancelled(db_session, export, monkeypatch, path, body, channel):
    token = _token(db_session)
    upstream_closed = threading.Event()

    def upstream(**kwargs):
        try:
            yield {'type': 'trace', 'trace': TRACE}
            yield {'type': 'delta', 'text': 'Teilantwort'}
            for _ in range(200):
                time.sleep(0.01)
                yield {'type': 'keepalive'}
            yield {'type': 'sources', 'sources': SOURCES}
            yield {'type': 'done'}
        finally:
            upstream_closed.set()

    monkeypatch.setattr(runtime_client, 'chat_stream', upstream)

    sent = _disconnecting_request(path, body, token, b'Teilantwort')

    assert sent[0]['status'] == 200
    [payload] = _wait_for_rows(db_session, answer_events.ANSWER_CANCELLED)
    _assert_valid(payload)
    assert payload['data']['channel'] == channel
    assert payload['data']['stage'] == 'stream'
    assert payload['collection_scope'] == ['hr']
    assert upstream_closed.wait(5)
    assert _payloads(db_session, answer_events.ANSWER_COMPLETED) == []
    assert _payloads(db_session, answer_events.ANSWER_FAILED) == []
    assert db_session.scalars(select(Message).where(Message.role == MessageRole.ASSISTANT)).all() == []


class _Upstream:
    def __init__(self, events: list[dict]) -> None:
        self.events = iter(events)
        self.read = False
        self.closed = threading.Event()

    def __iter__(self):
        return self

    def __next__(self) -> dict:
        self.read = True
        return next(self.events)

    def close(self) -> None:
        self.closed.set()


@pytest.mark.parametrize('path, body, channel', [
    ('/v1/chat/stream', {'bot_id': 'hr-bot', 'message': 'Frage'}, 'chat_stream'),
    (
        '/v1/chat/completions',
        {'model': 'hr-bot', 'messages': [{'role': 'user', 'content': 'Frage'}], 'stream': True},
        'openai_stream',
    ),
])
def test_a_disconnect_before_the_body_starts_queues_cancelled(db_session, export, monkeypatch, path, body, channel):
    token = _token(db_session)
    upstream = _Upstream(_stream_events())
    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: upstream)

    _disconnecting_request(path, body, token, None)

    [payload] = _wait_for_rows(db_session, answer_events.ANSWER_CANCELLED)
    _assert_valid(payload)
    assert payload['data']['channel'] == channel
    assert payload['data']['stage'] == 'generation'
    assert payload['collection_scope'] == ['hr', '__none__']
    assert upstream.read is False
    assert upstream.closed.wait(5)
    time.sleep(0.2)
    assert [p['event_name'] for p in _payloads(db_session)] == ['weave.answer.cancelled']


def test_a_completed_stream_closes_the_upstream_and_queues_no_cancelled(db_session, export, monkeypatch):
    token = _token(db_session)
    upstream = _Upstream(_stream_events())
    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: upstream)
    monkeypatch.setattr(runtime_client, 'conversation_title', lambda **kwargs: 'Titel')

    response = client.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'}, headers=auth_headers(token))

    assert response.status_code == 200
    assert upstream.closed.is_set()
    time.sleep(0.2)
    assert [p['event_name'] for p in _payloads(db_session)] == ['weave.answer.completed']


def test_a_disconnect_after_done_queues_no_cancelled(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    runtime.stream(_stream_events())
    title_started = threading.Event()

    def slow_title(**kwargs):
        title_started.set()
        time.sleep(0.2)
        return 'Titel'

    monkeypatch.setattr(runtime_client, 'conversation_title', slow_title)

    _disconnecting_request('/v1/chat/stream', {'bot_id': 'hr-bot', 'message': 'Frage'}, token, b'"done"')
    gc.collect()
    time.sleep(0.3)

    assert [payload['event_name'] for payload in _payloads(db_session)] == ['weave.answer.completed']


# --- feedback ----------------------------------------------------------------


def _answered(db_session, runtime, token) -> dict:
    runtime.blocking()
    return _chat(token).json()


def test_feedback_revisions_count_up_across_upsert_and_delete(db_session, runtime, export):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    url = f"/v1/messages/{body['message_id']}/feedback"

    client.put(url, json={'rating': 'helpful'}, headers=auth_headers(token))
    client.put(url, json={'rating': 'wrong', 'comment': 'Stimmt nicht'}, headers=auth_headers(token))
    client.delete(url, headers=auth_headers(token))
    client.delete(url, headers=auth_headers(token))
    client.put(url, json={'rating': 'outdated'}, headers=auth_headers(token))

    payloads = [p for p in _payloads(db_session) if p['event_name'] != 'weave.answer.completed']
    for payload in payloads:
        _assert_valid(payload)
        assert payload['answer_id'] == body['answer_id']
        assert payload['collection_scope'] == ['hr']
    assert [(p['event_name'], p['data']) for p in payloads] == [
        ('weave.feedback.upserted', {'revision': 1, 'rating': 'helpful', 'reason_code': None}),
        ('weave.feedback.upserted', {'revision': 2, 'rating': 'wrong', 'reason_code': None}),
        ('weave.feedback.deleted', {'revision': 3}),
        ('weave.feedback.upserted', {'revision': 4, 'rating': 'outdated', 'reason_code': None}),
    ]
    assert 'Stimmt nicht' not in json.dumps(payloads)


def test_feedback_on_a_legacy_answer_is_not_exported(db_session, export):
    user, token = make_user_with_token(db_session, username='legacy')
    conversation = Conversation(user_id=user.id, bot_id='hr-bot', chat_channel=False)
    db_session.add(conversation)
    db_session.flush()
    db_session.add(Message(conversation_id=conversation.id, role=MessageRole.USER, content='Frage'))
    message = Message(conversation_id=conversation.id, role=MessageRole.ASSISTANT, content='Alt', trace=TRACE)
    db_session.add(message)
    db_session.commit()

    response = client.put(f'/v1/messages/{message.id}/feedback', json={'rating': 'helpful'}, headers=auth_headers(token))

    assert response.status_code == 200
    assert _payloads(db_session) == []


def test_feedback_event_shares_the_rating_transaction(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)

    def broken(*args, **kwargs):
        raise RuntimeError('outbox down')

    monkeypatch.setattr(answer_events, 'enqueue', broken)

    with pytest.raises(RuntimeError):
        client.put(f"/v1/messages/{body['message_id']}/feedback", json={'rating': 'helpful'}, headers=auth_headers(token))

    get = client.get(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))
    assert all(message.get('feedback') is None for message in get.json()['messages'])


# --- erasure -----------------------------------------------------------------


@pytest.mark.parametrize('bulk', [False, True])
def test_deleting_a_conversation_requests_erasure_and_drops_pending_events(db_session, runtime, export, bulk):
    token = _token(db_session)
    first = _answered(db_session, runtime, token)
    second = _chat(token, conversation_id=first['conversation_id']).json()
    client.put(f"/v1/messages/{first['message_id']}/feedback", json={'rating': 'helpful'}, headers=auth_headers(token))
    assert len(_payloads(db_session)) == 3

    path = '/v1/conversations' if bulk else f"/v1/conversations/{first['conversation_id']}"
    assert client.delete(path, headers=auth_headers(token)).status_code == 204

    payloads = _payloads(db_session)
    assert {p['event_name'] for p in payloads} == {'weave.data.erasure_requested'}
    assert sorted(p['answer_id'] for p in payloads) == sorted([first['answer_id'], second['answer_id']])
    for payload in payloads:
        _assert_valid(payload)
        assert payload['data'] == {'scope': 'all'}
        assert payload['collection_scope'] == ['hr']


def test_erasure_rows_survive_without_the_conversation(db_session, runtime, export):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    assert db_session.get(Conversation, uuid.UUID(body['conversation_id'])) is None
    assert len(_rows(db_session, answer_events.ERASURE_REQUESTED)) == 1


def test_erasure_of_an_answer_outside_the_allowlist_names_no_collection(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    monkeypatch.setattr(settings, 'quality_export_collections', ['it'])

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    [payload] = _payloads(db_session, answer_events.ERASURE_REQUESTED)
    assert payload['collection_scope'] == []


def test_deleting_an_exported_answer_while_export_is_off_still_requests_erasure(
    db_session, runtime, export, monkeypatch
):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    [payload] = _payloads(db_session)
    _assert_valid(payload)
    assert payload['event_name'] == 'weave.data.erasure_requested'
    assert payload['answer_id'] == body['answer_id']
    assert payload['collection_scope'] == ['hr']


def test_an_erasure_queued_while_export_is_off_is_sent_once_export_is_on(
    db_session, runtime, export, pulse, monkeypatch
):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))
    pulse.respond(_accepted)
    later = answer_events.now() + timedelta(hours=settings.quality_export_outbox_max_age_hours + 1)

    assert quality_event_relay.relay_once(db_session, lambda: later) == 0
    monkeypatch.setattr(settings, 'quality_export_enabled', True)
    assert quality_event_relay.relay_once(db_session, lambda: later) == 1

    assert [json.loads(request.content)['event_name'] for request in pulse.requests] == [
        'weave.data.erasure_requested'
    ]


def _forget_export_identity(db_session, body) -> None:
    message = db_session.get(Message, body['message_id'], populate_existing=True)
    message.quality_export_tenant_id = message.quality_export_installation_id = None
    db_session.commit()


def test_an_erasure_without_tenant_or_installation_is_counted_as_lost(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    _forget_export_identity(db_session, body)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    monkeypatch.setattr(settings, 'quality_export_installation_id', '')

    assert client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token)).status_code == 204

    assert _payloads(db_session) == []
    assert answer_events.counters['lost'] == 1


def _identity(payload: dict) -> tuple[str, str]:
    return payload['tenant_id'], payload['installation_id']


@pytest.mark.parametrize('enabled', [True, False])
def test_an_exported_answer_keeps_its_export_identity(db_session, runtime, export, monkeypatch, enabled):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    url = f"/v1/messages/{body['message_id']}/feedback"
    client.put(url, json={'rating': 'helpful'}, headers=auth_headers(token))
    monkeypatch.setattr(settings, 'quality_export_enabled', enabled)
    monkeypatch.setattr(settings, 'quality_export_tenant_id', 'tenant-2' if enabled else '')
    monkeypatch.setattr(settings, 'quality_export_installation_id', 'installation-2' if enabled else '')

    client.put(url, json={'rating': 'wrong'}, headers=auth_headers(token))
    client.delete(url, headers=auth_headers(token))
    before_deletion = _payloads(db_session)
    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))
    [erasure] = _payloads(db_session)

    assert [payload['event_name'] for payload in before_deletion].count('weave.feedback.upserted') == 1 + enabled
    assert before_deletion[-1]['event_name'] == 'weave.feedback.deleted'
    assert erasure['event_name'] == 'weave.data.erasure_requested'
    for payload in [*before_deletion, erasure]:
        _assert_valid(payload)
        assert _identity(payload) == ('tenant-1', 'installation-1')


def test_an_answer_first_exported_through_feedback_keeps_that_identity(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    monkeypatch.setattr(answer_events, 'enqueue', _failing_once(answer_events.enqueue))
    body = _answered(db_session, runtime, token)
    client.put(f"/v1/messages/{body['message_id']}/feedback", json={'rating': 'helpful'}, headers=auth_headers(token))
    monkeypatch.setattr(settings, 'quality_export_installation_id', 'installation-2')

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    [erasure] = _payloads(db_session)
    assert _identity(erasure) == ('tenant-1', 'installation-1')


def test_an_erasure_without_a_stored_identity_uses_the_configured_one(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    _forget_export_identity(db_session, body)
    monkeypatch.setattr(settings, 'quality_export_installation_id', 'installation-2')

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    [erasure] = _payloads(db_session)
    assert _identity(erasure) == ('tenant-1', 'installation-2')


def test_a_never_exported_answer_gets_no_erasure(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    monkeypatch.setattr(settings, 'quality_export_collections', ['it'])
    body = _answered(db_session, runtime, token)
    assert _payloads(db_session) == []

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    assert _payloads(db_session) == []


def test_an_answer_created_while_export_was_off_gets_no_erasure(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    body = _answered(db_session, runtime, token)
    monkeypatch.setattr(settings, 'quality_export_enabled', True)

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    assert _payloads(db_session) == []


def test_an_answer_exported_only_through_feedback_gets_an_erasure(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    monkeypatch.setattr(answer_events, 'enqueue', _failing_once(answer_events.enqueue))
    body = _answered(db_session, runtime, token)
    assert _payloads(db_session) == []
    client.put(f"/v1/messages/{body['message_id']}/feedback", json={'rating': 'helpful'}, headers=auth_headers(token))

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    [payload] = _payloads(db_session)
    assert (payload['event_name'], payload['answer_id']) == ('weave.data.erasure_requested', body['answer_id'])


def test_deleting_a_conversation_drops_queued_events_of_never_exported_answers(db_session, runtime, export, monkeypatch):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    message = db_session.get(Message, body['message_id'])
    message.quality_exported_at = None
    db_session.commit()

    client.delete(f"/v1/conversations/{body['conversation_id']}", headers=auth_headers(token))

    assert _payloads(db_session) == []


def test_withdrawing_feedback_on_an_exported_answer_while_export_is_off_is_queued(
    db_session, runtime, export, monkeypatch
):
    token = _token(db_session)
    body = _answered(db_session, runtime, token)
    url = f"/v1/messages/{body['message_id']}/feedback"
    client.put(url, json={'rating': 'helpful'}, headers=auth_headers(token))
    monkeypatch.setattr(settings, 'quality_export_enabled', False)

    client.put(url, json={'rating': 'wrong'}, headers=auth_headers(token))
    client.delete(url, headers=auth_headers(token))

    feedback = [p for p in _payloads(db_session) if p['event_name'].startswith('weave.feedback.')]
    assert [(p['event_name'], p['data']['revision']) for p in feedback] == [
        ('weave.feedback.upserted', 1),
        ('weave.feedback.deleted', 2),
    ]
    _assert_valid(feedback[-1])


def test_feedback_on_a_never_exported_answer_while_export_is_off_is_not_queued(
    db_session, runtime, export, monkeypatch
):
    token = _token(db_session)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    body = _answered(db_session, runtime, token)
    url = f"/v1/messages/{body['message_id']}/feedback"
    client.put(url, json={'rating': 'helpful'}, headers=auth_headers(token))

    client.delete(url, headers=auth_headers(token))

    assert _payloads(db_session) == []


def _failing_once(real):
    calls = {'count': 0}

    def enqueue(*args, **kwargs):
        calls['count'] += 1
        if calls['count'] == 1:
            raise RuntimeError('outbox down')
        return real(*args, **kwargs)

    return enqueue


# --- relay -------------------------------------------------------------------


@pytest.fixture
def pulse(monkeypatch):
    class _Pulse:
        def __init__(self) -> None:
            self.requests: list[httpx.Request] = []
            self.responses: list = []

        def respond(self, *responses) -> None:
            self.responses = list(responses)

        def handle(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
            if isinstance(response, Exception):
                raise response
            if callable(response):
                return response(request)
            return response

    target = _Pulse()
    real_client = quality_event_relay._client

    def mocked_client() -> httpx.Client:
        built = real_client()
        built._transport = httpx.MockTransport(target.handle)
        return built

    monkeypatch.setattr(quality_event_relay, '_client', mocked_client)
    return target


def _queue(db_session, count=1, event_name=answer_events.ANSWER_COMPLETED, created_at=None) -> list[QualityEventOutbox]:
    rows = []
    for _ in range(count):
        row = answer_events.enqueue(
            db_session,
            event_name=event_name,
            answer_id=uuid.uuid4(),
            scope=['hr'],
            data={'scope': 'all'} if event_name == answer_events.ERASURE_REQUESTED else {'revision': 1},
        )
        if created_at is not None:
            row.created_at = created_at
            row.next_attempt_at = created_at
        rows.append(row)
    db_session.commit()
    return rows


def _accepted(request: httpx.Request) -> httpx.Response:
    return httpx.Response(202, json={'event_id': json.loads(request.content)['event_id'], 'status': 'accepted'})


def _row(db_session, event_id) -> QualityEventOutbox:
    db_session.commit()
    return db_session.scalars(
        select(QualityEventOutbox).where(QualityEventOutbox.event_id == event_id).execution_options(
            populate_existing=True
        )
    ).one()


def test_relay_delivers_one_envelope_per_request_with_idempotency_key(db_session, export, pulse):
    rows = _queue(db_session, 2)
    pulse.respond(_accepted)

    assert quality_event_relay.relay_once(db_session) == 2

    assert [request.headers['idempotency-key'] for request in pulse.requests] == [str(r.event_id) for r in rows]
    for request, row in zip(pulse.requests, rows):
        assert str(request.url) == ENDPOINT
        assert request.headers['authorization'] == 'Bearer pulse-token'
        assert request.headers['content-type'] == 'application/json'
        assert json.loads(request.content) == row.payload
        delivered = _row(db_session, row.event_id)
        assert delivered.status == 'delivered' and delivered.delivered_at is not None


def test_relay_accepts_a_duplicate_answer_and_retries_a_foreign_ack(db_session, export, pulse):
    duplicate, foreign = _queue(db_session, 2)
    pulse.respond(
        httpx.Response(200, json={'status': 'duplicate'}),
        httpx.Response(202, json={'event_id': str(uuid.uuid4()), 'status': 'accepted'}),
    )

    quality_event_relay.relay_once(db_session)

    assert _row(db_session, duplicate.event_id).status == 'delivered'
    retried = _row(db_session, foreign.event_id)
    assert (retried.status, retried.attempts) == ('pending', 1)
    assert 'another event_id' in retried.last_error


@pytest.mark.parametrize('status', [200, 202])
@pytest.mark.parametrize('event_name', [answer_events.ANSWER_COMPLETED, answer_events.ERASURE_REQUESTED])
@pytest.mark.parametrize(
    'body',
    [
        {'html': '<html>Login</html>'},
        {'content': b''},
        {'json': {}},
        {'json': []},
        {'json': {'status': 'ok'}},
        {'json': {'status': ['accepted']}},
    ],
    ids=str,
)
def test_an_answer_that_acknowledges_nothing_defers_the_target(
    db_session, export, pulse, caplog, status, event_name, body
):
    unconfirmed, following = _queue(db_session, 2, event_name=event_name)
    pulse.respond(httpx.Response(status, **body))

    quality_event_relay.relay_once(db_session)

    stored = _row(db_session, unconfirmed.event_id)
    assert (stored.status, stored.attempts) == ('pending', 1)
    assert stored.last_error == f'HTTP {status} unexpected acknowledgement'
    assert (_row(db_session, following.event_id).status, len(pulse.requests)) == ('pending', 1)
    assert quality_event_relay.paused_until() is not None
    assert 'unexpected acknowledgement' in caplog.text


@pytest.mark.parametrize('answer', ['accepted', 'duplicate', 'suppressed'])
def test_a_contract_status_without_event_id_is_a_delivery(db_session, export, pulse, answer):
    [row] = _queue(db_session, 1)
    pulse.respond(httpx.Response(202, json={'status': answer}))

    quality_event_relay.relay_once(db_session)

    assert _row(db_session, row.event_id).status == 'delivered'


@pytest.mark.parametrize('status', [400, 409, 413, 415, 422])
def test_relay_isolates_permanently_rejected_events(db_session, export, pulse, status):
    rejected, following = _queue(db_session, 2)
    pulse.respond(httpx.Response(status, json={'code': 'x'}), _accepted)

    quality_event_relay.relay_once(db_session)

    isolated = _row(db_session, rejected.event_id)
    assert (isolated.status, isolated.attempts, isolated.last_error) == ('isolated', 1, f'HTTP {status}')
    assert _row(db_session, following.event_id).status == 'delivered'
    assert answer_events.counters['isolated'] == 1


@pytest.mark.parametrize('status', [400, 409, 413, 415, 422])
def test_relay_keeps_a_rejected_erasure_pending(db_session, export, pulse, caplog, status):
    [rejected] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED)
    [following] = _queue(db_session, 1)
    pulse.respond(httpx.Response(status, json={'code': 'x'}), _accepted)
    current = answer_events.now()

    assert quality_event_relay.relay_once(db_session, lambda: current) == 2

    stored = _row(db_session, rejected.event_id)
    assert (stored.status, stored.attempts, stored.last_error) == ('pending', 1, f'HTTP {status}')
    assert stored.next_attempt_at.replace(tzinfo=None) > current.replace(tzinfo=None)
    assert _row(db_session, following.event_id).status == 'delivered'
    assert answer_events.counters['isolated'] == 0
    assert [record.levelname for record in caplog.records if str(rejected.event_id) in record.getMessage()] == ['ERROR']
    longest = timedelta(seconds=quality_event_relay.MAX_BACKOFF_SECONDS)
    for _ in range(15):
        current += longest
        quality_event_relay.relay_once(db_session, lambda: current)
    assert _row(db_session, rejected.event_id).status == 'delivered'


MISMATCH = {'detail': 'tenant_id or installation_id does not match the credential', 'code': 'tenant_mismatch'}


def test_a_token_of_another_installation_pauses_the_target(db_session, export, pulse):
    first, second = _queue(db_session, 2)
    [erasure] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED)
    pulse.respond(httpx.Response(422, json=MISMATCH))
    current = answer_events.now()

    assert quality_event_relay.relay_once(db_session, lambda: current) == 1

    assert quality_event_relay.paused_until() == current + quality_event_relay.AUTH_PAUSE
    assert {_row(db_session, row.event_id).status for row in (first, second, erasure)} == {'pending'}
    assert _row(db_session, first.event_id).last_error == 'HTTP 422 tenant_mismatch'
    pulse.respond(_accepted)
    assert quality_event_relay.relay_once(db_session, lambda: current + quality_event_relay.AUTH_PAUSE) == 3
    assert {_row(db_session, row.event_id).status for row in (first, second, erasure)} == {'delivered'}


@pytest.mark.parametrize('setting', ['quality_export_tenant_id', 'quality_export_installation_id'])
def test_an_event_of_a_former_identity_never_pauses_the_target(db_session, export, pulse, monkeypatch, setting):
    [erasure] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED)
    [former] = _queue(db_session, 1)
    monkeypatch.setattr(settings, setting, 'renamed')
    [current_event] = _queue(db_session, 1)
    pulse.respond(httpx.Response(422, json=MISMATCH), httpx.Response(422, json=MISMATCH), _accepted)

    assert quality_event_relay.relay_once(db_session) == 3

    assert quality_event_relay.paused_until() is None
    for row in (erasure, former):
        stored = _row(db_session, row.event_id)
        assert (stored.status, stored.attempts) == ('pending', 1)
    assert _row(db_session, current_event.event_id).status == 'delivered'


def test_relay_start_requeues_isolated_erasures_once(db_session, export, pulse, monkeypatch):
    [erasure] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED)
    [answer] = _queue(db_session, 1)
    for row in (erasure, answer):
        stored = _row(db_session, row.event_id)
        stored.status, stored.attempts = 'isolated', 7
        stored.next_attempt_at = answer_events.now() + timedelta(hours=1)
    db_session.commit()
    pulse.respond(_accepted)
    requeue = quality_event_relay.requeue_isolated_erasures
    calls = []

    def failing_first(db):
        calls.append(db)
        if len(calls) == 1:
            raise RuntimeError('database down')
        return requeue(db)

    monkeypatch.setattr(quality_event_relay, 'requeue_isolated_erasures', failing_first)

    class _Stopped:
        rounds = 0

        def wait(self, seconds):
            self.rounds += 1
            return self.rounds >= 3

    quality_event_relay._relay_until(_Stopped())

    assert len(calls) == 2
    assert _row(db_session, erasure.event_id).status == 'delivered'
    assert _row(db_session, answer.event_id).status == 'isolated'


@pytest.mark.parametrize('status', [401, 403])
def test_relay_pauses_the_target_on_a_refused_credential(db_session, export, pulse, status):
    first, second = _queue(db_session, 2)
    pulse.respond(httpx.Response(status))
    current = answer_events.now()

    quality_event_relay.relay_once(db_session, lambda: current)

    assert len(pulse.requests) == 1
    assert quality_event_relay.paused_until() == current + quality_event_relay.AUTH_PAUSE
    for row in (first, second):
        stored = _row(db_session, row.event_id)
        assert stored.status == 'pending'
        assert stored.next_attempt_at.replace(tzinfo=None) <= current.replace(tzinfo=None)

    pulse.respond(_accepted)
    assert quality_event_relay.relay_once(db_session, lambda: current + timedelta(minutes=1)) == 0
    assert len(pulse.requests) == 1
    assert quality_event_relay.relay_once(db_session, lambda: current + quality_event_relay.AUTH_PAUSE) == 2
    assert _row(db_session, second.event_id).status == 'delivered'


def test_relay_honours_retry_after_on_429_for_the_whole_target(db_session, export, pulse):
    first, second = _queue(db_session, 2)
    pulse.respond(httpx.Response(429, headers={'Retry-After': '600'}))
    current = answer_events.now()

    quality_event_relay.relay_once(db_session, lambda: current)

    assert len(pulse.requests) == 1
    for row in (first, second):
        stored = _row(db_session, row.event_id)
        assert stored.status == 'pending'
        assert stored.next_attempt_at.replace(tzinfo=None) >= (current + timedelta(seconds=600)).replace(tzinfo=None)
    assert _row(db_session, first.event_id).attempts == 1
    assert _row(db_session, second.event_id).attempts == 0


class _SlowClock:
    def __init__(self, pulse, seconds_per_request: int) -> None:
        self.start = answer_events.now()
        self.pulse = pulse
        self.step = timedelta(seconds=seconds_per_request)

    def __call__(self):
        return self.start + self.step * len(self.pulse.requests)


def test_retry_after_counts_from_the_response_of_a_slow_batch(db_session, export, pulse):
    rows = _queue(db_session, 42)
    pulse.respond(*[_accepted] * 40, httpx.Response(429, headers={'Retry-After': '30'}))
    clock = _SlowClock(pulse, 1)

    assert quality_event_relay.relay_once(db_session, clock) == 41

    until = clock.start + timedelta(seconds=41 + 30)
    assert quality_event_relay.paused_until() == until
    for row in rows[40:]:
        assert _row(db_session, row.event_id).next_attempt_at.replace(tzinfo=None) >= until.replace(tzinfo=None)


def test_a_credential_pause_counts_from_the_response(db_session, export, pulse):
    _queue(db_session, 2)
    pulse.respond(_accepted, httpx.Response(401))
    clock = _SlowClock(pulse, 10)

    quality_event_relay.relay_once(db_session, clock)

    assert quality_event_relay.paused_until() == clock.start + timedelta(seconds=20) + quality_event_relay.AUTH_PAUSE


def test_an_event_backoff_counts_from_the_response(db_session, export, pulse):
    [foreign] = _queue(db_session, 1)
    pulse.respond(httpx.Response(202, json={'event_id': str(uuid.uuid4())}))
    clock = _SlowClock(pulse, 10)

    quality_event_relay.relay_once(db_session, clock)

    due = _row(db_session, foreign.event_id).next_attempt_at.replace(tzinfo=None)
    assert due > (clock.start + timedelta(seconds=10)).replace(tzinfo=None)


def test_retry_after_accepts_an_http_date():
    current = answer_events.now().replace(microsecond=0)
    moment = current + timedelta(seconds=120)
    response = httpx.Response(503, headers={'Retry-After': moment.strftime('%a, %d %b %Y %H:%M:%S GMT')})
    assert quality_event_relay.retry_after(response, current) == timedelta(seconds=120)
    assert quality_event_relay.retry_after(httpx.Response(503, headers={'Retry-After': 'soon'}), current) is None


def test_relay_defers_the_whole_target_on_a_server_error(db_session, export, pulse):
    failing, following = _queue(db_session, 2)
    pulse.respond(httpx.Response(503), _accepted)
    current = answer_events.now()

    assert quality_event_relay.relay_once(db_session, lambda: current) == 1

    assert len(pulse.requests) == 1
    stored = _row(db_session, failing.event_id)
    assert (stored.status, stored.attempts, stored.last_error) == ('pending', 1, 'HTTP 503')
    delay = stored.next_attempt_at.replace(tzinfo=None) - current.replace(tzinfo=None)
    base = timedelta(seconds=quality_event_relay.BASE_BACKOFF_SECONDS)
    assert base / 2 <= delay <= base
    assert (_row(db_session, following.event_id).status, _row(db_session, following.event_id).attempts) == (
        'pending', 0
    )
    assert quality_event_relay.relay_once(db_session, lambda: current) == 0
    assert len(pulse.requests) == 1


def test_an_event_that_always_fails_does_not_starve_the_others(db_session, export, pulse):
    poison, *others = _queue(db_session, 3)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers['idempotency-key'] == str(poison.event_id):
            return httpx.Response(500)
        return _accepted(request)

    pulse.respond(respond)
    current = answer_events.now()

    for _ in range(12):
        quality_event_relay.relay_once(db_session, lambda: current)
        current += timedelta(seconds=quality_event_relay.BASE_BACKOFF_SECONDS)

    assert all(_row(db_session, row.event_id).status == 'delivered' for row in others)
    assert _row(db_session, poison.event_id).status == 'pending'


def test_a_rate_limited_backlog_gets_one_request_until_retry_after(db_session, export, pulse):
    _queue(db_session, 160)
    pulse.respond(httpx.Response(429, headers={'Retry-After': '600'}), _accepted)
    current = answer_events.now()

    rounds = [quality_event_relay.relay_once(db_session, lambda: current) for _ in range(4)]

    assert len(pulse.requests) == 1
    assert rounds == [1, 0, 0, 0]
    assert quality_event_relay.paused_until() == current + timedelta(seconds=600)
    assert quality_event_relay.relay_once(db_session, lambda: current + timedelta(seconds=599)) == 0
    assert quality_event_relay.relay_once(db_session, lambda: current + timedelta(seconds=600)) == quality_event_relay.BATCH_SIZE


def test_relay_loop_waits_after_a_deferred_round(monkeypatch):
    waits = []

    class _Stopped:
        def wait(self, seconds):
            waits.append(seconds)
            return len(waits) >= 2

    results = iter([1, quality_event_relay.BATCH_SIZE])
    monkeypatch.setattr(quality_event_relay, 'relay_once', lambda db: next(results))

    quality_event_relay._relay_until(_Stopped())

    assert waits == [quality_event_relay.IDLE_INTERVAL_SECONDS, 0]


def test_a_target_deferral_never_shortens_a_credential_pause(db_session, export, pulse):
    _queue(db_session, 1)
    current = answer_events.now()
    quality_event_relay._pause(current + quality_event_relay.AUTH_PAUSE)
    pulse.respond(httpx.Response(429, headers={'Retry-After': '1'}))

    assert quality_event_relay.relay_once(db_session, lambda: current + quality_event_relay.AUTH_PAUSE) == 1

    assert quality_event_relay.paused_until() == current + quality_event_relay.AUTH_PAUSE + timedelta(seconds=1)
    quality_event_relay._pause(current)
    assert quality_event_relay.paused_until() == current + quality_event_relay.AUTH_PAUSE + timedelta(seconds=1)


def test_backoff_grows_exponentially_up_to_the_cap():
    for attempts in range(1, 20):
        delay = min(quality_event_relay.MAX_BACKOFF_SECONDS, quality_event_relay.BASE_BACKOFF_SECONDS * 2 ** (attempts - 1))
        value = quality_event_relay.backoff(attempts).total_seconds()
        assert delay / 2 <= value <= delay


@pytest.mark.parametrize('error', [httpx.ReadTimeout('slow'), httpx.ConnectError('refused')])
def test_relay_defers_the_target_on_timeouts_and_transport_errors(db_session, export, pulse, error):
    first, second = _queue(db_session, 2)
    pulse.respond(error)

    quality_event_relay.relay_once(db_session)

    assert len(pulse.requests) == 1
    assert _row(db_session, first.event_id).last_error == ('timeout' if isinstance(error, httpx.TimeoutException) else 'unreachable')
    assert _row(db_session, first.event_id).attempts == 1
    assert _row(db_session, second.event_id).attempts == 0
    assert _row(db_session, second.event_id).status == 'pending'


def test_relay_skips_rows_that_are_not_due(db_session, export, pulse):
    [row] = _queue(db_session, 1)
    pulse.respond(_accepted)
    stored = _row(db_session, row.event_id)
    stored.next_attempt_at = answer_events.now() + timedelta(minutes=5)
    db_session.commit()

    assert quality_event_relay.relay_once(db_session) == 0
    assert pulse.requests == []


def test_relay_drops_old_undelivered_events_but_never_erasures(db_session, export, pulse):
    old = answer_events.now() - timedelta(hours=settings.quality_export_outbox_max_age_hours, minutes=1)
    [expired] = _queue(db_session, 1, created_at=old)
    [erasure] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED, created_at=old)
    [fresh] = _queue(db_session, 1)
    pulse.respond(httpx.Response(503))

    quality_event_relay.relay_once(db_session)

    remaining = {row.event_id for row in _rows(db_session)}
    assert expired.event_id not in remaining
    assert {erasure.event_id, fresh.event_id} <= remaining
    assert answer_events.counters['dropped'] == 1


def test_a_withdrawn_rating_waits_as_long_as_erasures_are_kept(db_session, export, pulse):
    now = answer_events.now()
    waiting = now - timedelta(hours=settings.quality_export_outbox_max_age_hours, minutes=1)
    expired = now - timedelta(days=settings.quality_export_erasure_retention_days, minutes=1)
    [withdrawn] = _queue(db_session, 1, event_name=answer_events.FEEDBACK_DELETED, created_at=waiting)
    [isolated] = _queue(db_session, 1, event_name=answer_events.FEEDBACK_DELETED, created_at=waiting)
    isolated.status = 'isolated'
    db_session.commit()
    _queue(db_session, 1, event_name=answer_events.FEEDBACK_DELETED, created_at=expired)
    pulse.respond(_accepted)

    assert quality_event_relay.relay_once(db_session) == 1

    assert [request.headers['idempotency-key'] for request in pulse.requests] == [str(withdrawn.event_id)]
    assert [row.event_id for row in _rows(db_session)] == [withdrawn.event_id]
    assert answer_events.counters['dropped'] == 1


def test_relay_never_prunes_an_isolated_erasure(db_session, export):
    old = answer_events.now() - timedelta(days=30)
    [erasure] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED, created_at=old)
    [isolated] = _queue(db_session, 1, created_at=old)
    for row in (erasure, isolated):
        _row(db_session, row.event_id).status = 'isolated'
    db_session.commit()

    quality_event_relay.prune(db_session, answer_events.now())

    remaining = {row.event_id for row in _rows(db_session)}
    assert remaining == {erasure.event_id}
    assert answer_events.counters['dropped'] == 0


def test_relay_prunes_delivered_rows_after_the_retention(db_session, export):
    rows = _queue(db_session, 2)
    current = answer_events.now()
    for row, delivered_at in zip(rows, (current - timedelta(hours=2), current - timedelta(minutes=5))):
        stored = _row(db_session, row.event_id)
        stored.status, stored.delivered_at = 'delivered', delivered_at
    db_session.commit()

    quality_event_relay.prune(db_session, current)

    assert [row.event_id for row in _rows(db_session)] == [rows[1].event_id]


def _delivered_erasures(db_session, *delivered_at) -> list[QualityEventOutbox]:
    rows = _queue(db_session, len(delivered_at), event_name=answer_events.ERASURE_REQUESTED)
    for row, moment in zip(rows, delivered_at):
        stored = _row(db_session, row.event_id)
        stored.status, stored.delivered_at, stored.attempts = 'delivered', moment, 3
    db_session.commit()
    return rows


def test_relay_keeps_delivered_erasures_for_the_configured_days(db_session, export, monkeypatch):
    monkeypatch.setattr(settings, 'quality_export_erasure_retention_days', 30)
    current = answer_events.now()
    kept, expired = _delivered_erasures(
        db_session, current - timedelta(days=29, hours=23), current - timedelta(days=30, minutes=1)
    )

    quality_event_relay.prune(db_session, current)

    assert [row.event_id for row in _rows(db_session)] == [kept.event_id]


def test_cli_requeues_erasures_delivered_since_a_utc_date(db_session, export, pulse, capsys):
    before, first, later = _delivered_erasures(
        db_session,
        datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
    )
    [answer] = _queue(db_session, 1)
    stored = _row(db_session, answer.event_id)
    stored.status, stored.delivered_at = 'delivered', datetime(2026, 12, 5, tzinfo=timezone.utc)
    db_session.commit()

    assert cli_main(['requeue-erasures', '--since', '2026-12-01']) == 0

    assert 'requeued 2 erasure request(s)' in capsys.readouterr().out
    assert _row(db_session, before.event_id).status == 'delivered'
    assert _row(db_session, answer.event_id).status == 'delivered'
    for row in (first, later):
        requeued = _row(db_session, row.event_id)
        assert (requeued.status, requeued.attempts, requeued.delivered_at) == ('pending', 0, None)
    pulse.respond(_accepted)
    assert quality_event_relay.relay_once(db_session) == 2
    assert {request.headers['idempotency-key'] for request in pulse.requests} == {
        str(first.event_id), str(later.event_id)
    }


def test_cli_rejects_an_invalid_requeue_date(capsys):
    with pytest.raises(SystemExit):
        cli_main(['requeue-erasures', '--since', 'yesterday'])
    assert '--since' in capsys.readouterr().err


def _start_without_export(monkeypatch) -> None:
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    before = set(threading.enumerate())
    assert quality_event_relay.start_relay() is None
    for thread in set(threading.enumerate()) - before:
        thread.join(timeout=10)


def test_relay_does_nothing_while_export_is_disabled(db_session, export, pulse, monkeypatch):
    _queue(db_session, 1)
    monkeypatch.setattr(settings, 'quality_export_enabled', False)
    pulse.respond(_accepted)

    assert quality_event_relay.relay_once(db_session) == 0
    _start_without_export(monkeypatch)
    assert pulse.requests == []


def test_a_start_without_export_reports_waiting_deletions_and_prunes(db_session, export, pulse, monkeypatch, caplog):
    old = answer_events.now() - timedelta(hours=settings.quality_export_outbox_max_age_hours + 1)
    erasures = _queue(db_session, 2, event_name=answer_events.ERASURE_REQUESTED, created_at=old)
    [withdrawn] = _queue(db_session, 1, event_name=answer_events.FEEDBACK_DELETED, created_at=old)
    [delivered] = _queue(db_session, 1, event_name=answer_events.ERASURE_REQUESTED)
    delivered.status, delivered.delivered_at = 'delivered', answer_events.now()
    db_session.commit()
    _queue(db_session, 1, created_at=old)

    _start_without_export(monkeypatch)

    [warning] = [record.getMessage() for record in caplog.records if 'waiting' in record.getMessage()]
    assert '2 erasure request(s) and 1 feedback deletion(s)' in warning
    remaining = {row.event_id for row in _rows(db_session)}
    assert remaining == {row.event_id for row in (*erasures, withdrawn, delivered)}
    assert pulse.requests == []


def test_a_start_without_export_and_without_waiting_deletions_is_silent(db_session, export, monkeypatch, caplog):
    _queue(db_session, 1)

    _start_without_export(monkeypatch)

    assert caplog.records == []


def test_a_failing_database_does_not_stop_a_start_without_export(db_session, export, monkeypatch, caplog):
    def failing(*_args):
        raise RuntimeError('database down')

    monkeypatch.setattr(quality_event_relay, 'prune', failing)

    _start_without_export(monkeypatch)

    assert 'database down' in caplog.text


def test_frozen_payload_is_sent_as_queued(db_session, runtime, export, pulse, monkeypatch):
    token = _token(db_session)
    runtime.blocking()
    _chat(token)
    [queued] = _payloads(db_session)
    monkeypatch.setattr(settings, 'quality_export_tenant_id', 'tenant-2')
    monkeypatch.setattr(settings, 'quality_export_metadata_allowlist', [])
    pulse.respond(_accepted)

    quality_event_relay.relay_once(db_session)

    assert json.loads(pulse.requests[0].content) == queued


# --- configuration -----------------------------------------------------------


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


ENABLED = {
    'quality_export_enabled': True,
    'quality_export_endpoint': ENDPOINT,
    'quality_export_token': 'pulse-token',
    'quality_export_tenant_id': 'tenant-1',
    'quality_export_installation_id': 'installation-1',
}


def test_export_config_defaults_are_valid():
    config = _settings()
    assert config.quality_export_enabled is False
    assert config.quality_export_profile == 'quality'
    assert config.quality_export_outbox_max_age_hours == 24
    assert config.quality_export_erasure_retention_days == 90
    assert quality_export_config_problem(config) is None
    assert quality_export_config_problem(_settings(**ENABLED)) is None


@pytest.mark.parametrize(
    'overrides, problem',
    [
        ({'quality_export_profile': 'full'}, 'QUALITY_EXPORT_PROFILE=full is not supported'),
        ({'quality_export_profile': 'verbose'}, 'QUALITY_EXPORT_PROFILE must be one of'),
        ({'quality_export_metadata_allowlist': ['owner']}, 'QUALITY_EXPORT_METADATA_ALLOWLIST'),
        ({'quality_export_collections': ['*']}, 'QUALITY_EXPORT_COLLECTIONS'),
        ({'quality_export_collections': [' hr']}, 'QUALITY_EXPORT_COLLECTIONS'),
        ({**ENABLED, 'quality_export_endpoint': ''}, 'requires QUALITY_EXPORT_ENDPOINT'),
        ({**ENABLED, 'quality_export_token': ''}, 'requires QUALITY_EXPORT_TOKEN'),
        ({**ENABLED, 'quality_export_tenant_id': ' '}, 'requires QUALITY_EXPORT_TENANT_ID'),
        ({**ENABLED, 'quality_export_installation_id': ''}, 'requires QUALITY_EXPORT_INSTALLATION_ID'),
        ({**ENABLED, 'quality_export_endpoint': 'pulse:8000'}, 'http(s) URL'),
        ({**ENABLED, 'quality_export_tenant_id': 't' * 201}, 'at most 200'),
    ],
)
def test_export_config_problems(overrides, problem):
    assert problem in (quality_export_config_problem(_settings(**overrides)) or '')


def test_max_age_must_be_positive():
    with pytest.raises(ValueError):
        _settings(quality_export_outbox_max_age_hours=0)


def test_erasure_retention_must_be_positive():
    with pytest.raises(ValueError):
        _settings(quality_export_erasure_retention_days=0)


def test_app_refuses_to_start_with_an_incomplete_export_config(tmp_path):
    import os
    import subprocess
    import sys

    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith(('QUALITY_EXPORT_', 'SECRET_KEY'))
    }
    env.update(
        PYTHONPATH=str(backend_dir),
        DATABASE_URL=f'sqlite:///{tmp_path}/app.db',
        SECRET_KEY='q7F2k9Lm4Xz8Rt1Vb6Nw3Hy5Pc0Sd2Ge',
        QUALITY_EXPORT_ENABLED='true',
    )
    result = subprocess.run(
        [sys.executable, '-c', 'import app.main'], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert 'QUALITY_EXPORT_ENABLED=true requires QUALITY_EXPORT_ENDPOINT' in result.stderr
    assert 'refusing to start' in result.stderr
