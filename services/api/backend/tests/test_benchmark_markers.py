import json

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.models import Message, MessageRole, QualityEventOutbox, QualitySignalOutbox, SearchEvent
from app.services import answer_events, quality_signals, retrieval_client, runtime_client, technical_identity
from tests.conftest import auth_headers, client, make_user_with_token
from tests.test_quality_export import VALIDATOR
from tests.test_technical_identities import _Ingest

TOKEN = 'wti_' + 'c' * 43
RUN = 'run-2026.12:01'
QUERY = 'q_17'
MARKER = {'X-Weave-Run-Id': RUN, 'X-Weave-Query-Id': QUERY}
BENCHMARK_SCOPES = ['search', 'chat', 'benchmark']

HIT = {
    'rank': 1, 'document_id': 'd1', 'chunk_id': 1, 'collection': 'handbuch', 'source_job_id': 'job-1',
    'document_version': 2, 'lineage_id': 'lin-1', 'citation_id': 'cit-1', 'scores': {'rrf': 0.03, 'rerank': 0.8},
    'used': True, 'cited': True,
}
TRACE = {
    'intent': 'knowledge',
    'model': 'model-a',
    'outcome': 'answered',
    'guard': None,
    'retrieval': {'collections': ['handbuch'], 'hits': [HIT], 'search': {'index_version': 'idx-9'}},
    'content_spaces': ['handbuch'],
}
UNANSWERED_TRACE = {
    'intent': 'knowledge',
    'outcome': 'no_context',
    'guard': {'triggered': True, 'reason': 'no_context'},
    'retrieval': {'collections': ['handbuch'], 'hits': [], 'search': {}},
}
SOURCES = [{'document_id': 'd1', 'chunk_id': 1, 'ref': 1, 'uncited': False, 'collection': 'handbuch'}]

CHAT_ROUTES = ['chat', 'chat_stream', 'openai', 'openai_stream']


class _Runtime:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.trace: dict = TRACE
        self.reject: tuple[int, str] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append((request.url.path, body))
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        if self.reject is not None:
            return httpx.Response(self.reject[0], json={'detail': self.reject[1]})
        if request.url.path == '/internal/chat/stream':
            events = [
                {'type': 'trace', 'trace': {'intent': 'knowledge'}},
                {'type': 'delta', 'text': 'Antwort'},
                {'type': 'trace', 'trace': self.trace},
                {'type': 'sources', 'sources': SOURCES},
                {'type': 'done'},
            ]
            return httpx.Response(200, text=''.join(f'data: {json.dumps(event)}\n\n' for event in events))
        return httpx.Response(200, json={'answer': 'Antwort', 'sources': SOURCES, 'trace': self.trace})

    def chat_calls(self) -> list[dict]:
        return [body for path, body in self.calls if path in ('/internal/chat', '/internal/chat/stream')]


class _Retrieval:
    def __init__(self) -> None:
        self.answer: dict = {'results': [], 'trace': {'index_version': 'idx-9', 'indexed_at': '2026-12-20T08:00:00Z'}}
        self.calls: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(self.answer).encode()))


@pytest.fixture(autouse=True)
def ingest(monkeypatch):
    fake = _Ingest()
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.test')
    monkeypatch.setattr(settings, 'ingest_service_token', 'api-ingest-token')
    real_client = technical_identity._client

    def client_with_fake_transport():
        with real_client() as real:
            return httpx.Client(
                base_url=real.base_url, headers=real.headers, transport=httpx.MockTransport(fake.handle)
            )

    monkeypatch.setattr(technical_identity, '_client', client_with_fake_transport)
    monkeypatch.setattr('app.core.auth._refresh_ingest_identity', lambda db, user: user)
    technical_identity.clear_caches()
    yield fake
    technical_identity.clear_caches()


@pytest.fixture(autouse=True)
def runtime(monkeypatch):
    fake = _Runtime()
    monkeypatch.setattr(
        runtime_client, '_client',
        lambda **_: httpx.Client(base_url='http://runtime.test', transport=httpx.MockTransport(fake.handle)),
    )
    return fake


@pytest.fixture(autouse=True)
def retrieval(monkeypatch):
    fake = _Retrieval()
    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://retrieval.test', transport=httpx.MockTransport(fake.handle)),
    )
    return fake


@pytest.fixture(autouse=True)
def export(monkeypatch):
    monkeypatch.setattr(settings, 'quality_export_enabled', True)
    monkeypatch.setattr(settings, 'quality_export_endpoint', 'https://pulse.test/v1/events')
    monkeypatch.setattr(settings, 'quality_export_token', 'pulse-token')
    monkeypatch.setattr(settings, 'quality_export_tenant_id', 'tenant-1')
    monkeypatch.setattr(settings, 'quality_export_installation_id', 'installation-1')
    monkeypatch.setattr(settings, 'quality_export_collections', ['handbuch', 'faq'])
    monkeypatch.setattr(settings, 'quality_export_metadata_allowlist', [])
    monkeypatch.setattr(answer_events, 'counters', {'lost': 0, 'dropped': 0, 'isolated': 0})


@pytest.fixture(autouse=True)
def signals(monkeypatch):
    monkeypatch.setattr(settings, 'quality_signals_enabled', True)
    monkeypatch.setattr(quality_signals, 'flush_outbox_in_background', lambda: None)


def _identity(ingest, scopes=BENCHMARK_SCOPES, **fields) -> dict[str, str]:
    ingest.grant(TOKEN, scopes=scopes, allowed_bots=['bot-a'], allowed_collections=['handbuch', 'faq'], **fields)
    return auth_headers(TOKEN)


def _person(db_session) -> dict[str, str]:
    _, token = make_user_with_token(db_session, username='person')
    return auth_headers(token)


def _call(route: str, headers: dict[str, str], bot: str = 'bot-a') -> httpx.Response:
    if route == 'search':
        return client.post('/v1/search', json={'query': 'Wie beantrage ich Urlaub?'}, headers=headers)
    if route in ('chat', 'chat_stream'):
        path = '/v1/chat' if route == 'chat' else '/v1/chat/stream'
        return client.post(path, json={'bot_id': bot, 'message': 'Wie beantrage ich Urlaub?'}, headers=headers)
    return client.post(
        '/v1/chat/completions',
        json={'model': bot, 'messages': [{'role': 'user', 'content': 'Wie beantrage ich Urlaub?'}],
              'stream': route == 'openai_stream'},
        headers=headers,
    )


def _payloads(db_session, event_name: str | None = None) -> list[dict]:
    db_session.commit()
    query = select(QualityEventOutbox).order_by(QualityEventOutbox.created_at)
    if event_name is not None:
        query = query.where(QualityEventOutbox.event_name == event_name)
    payloads = [row.payload for row in db_session.scalars(query.execution_options(populate_existing=True))]
    for payload in payloads:
        VALIDATOR.validate(payload)
    return payloads


def _count(db_session, model) -> int:
    db_session.commit()
    return db_session.scalar(select(func.count()).select_from(model))


def _assert_benchmark(payload: dict) -> None:
    assert (payload['purpose'], payload['run_id'], payload['query_id']) == ('benchmark', RUN, QUERY)


# --- who may send a marker ---------------------------------------------------


@pytest.mark.parametrize('route', ['search', *CHAT_ROUTES])
@pytest.mark.parametrize('marker', [MARKER, {'X-Weave-Run-Id': RUN}, {'X-Weave-Query-Id': 'no valid value'}])
@pytest.mark.parametrize('caller', ['person', 'identity_without_scope'])
def test_a_marker_from_a_caller_without_the_benchmark_scope_is_403(
    db_session, ingest, runtime, retrieval, route, marker, caller
):
    headers = _person(db_session) if caller == 'person' else _identity(ingest, scopes=['search', 'chat'])

    response = _call(route, {**headers, **marker})

    assert response.status_code == 403
    assert response.json() == {'detail': 'benchmark_not_allowed'}
    assert 'X-Weave-Purpose' not in response.headers
    assert runtime.calls == [] and retrieval.calls == []
    assert _count(db_session, QualityEventOutbox) == 0


@pytest.mark.parametrize('route', ['search', *CHAT_ROUTES])
@pytest.mark.parametrize('marker', [
    {'X-Weave-Run-Id': RUN},
    {'X-Weave-Query-Id': QUERY},
    {'X-Weave-Run-Id': RUN, 'X-Weave-Query-Id': ''},
    {'X-Weave-Run-Id': 'run 1', 'X-Weave-Query-Id': QUERY},
    {'X-Weave-Run-Id': RUN, 'X-Weave-Query-Id': 'q/1'},
    {'X-Weave-Run-Id': 'r' * 201, 'X-Weave-Query-Id': QUERY},
])
def test_an_incomplete_or_malformed_marker_of_a_benchmark_identity_is_400(ingest, runtime, retrieval, route, marker):
    response = _call(route, {**_identity(ingest), **marker})

    assert response.status_code == 400
    assert response.json() == {'detail': 'benchmark_marker_invalid'}
    assert 'X-Weave-Purpose' not in response.headers
    assert runtime.calls == [] and retrieval.calls == []


def test_the_route_scope_is_checked_before_the_marker(ingest, runtime):
    response = _call('chat', {**_identity(ingest, scopes=['search', 'benchmark']), **MARKER})

    assert response.json() == {'detail': 'scope not granted'}
    assert 'X-Weave-Purpose' not in response.headers


def test_the_longest_allowed_marker_values_are_accepted(db_session, ingest, runtime):
    run, query = 'R' * 200, 'a.b_c:d-0'
    response = _call('chat', {**_identity(ingest), 'X-Weave-Run-Id': run, 'X-Weave-Query-Id': query})

    assert response.status_code == 200
    (payload,) = _payloads(db_session, answer_events.ANSWER_COMPLETED)
    assert (payload['run_id'], payload['query_id']) == (run, query)


# --- marked requests ----------------------------------------------------------


@pytest.mark.parametrize('route', CHAT_ROUTES)
def test_a_marked_chat_turn_is_a_benchmark_answer(db_session, ingest, runtime, route):
    response = _call(route, {**_identity(ingest), **MARKER})

    assert response.status_code == 200
    assert response.headers['X-Weave-Purpose'] == 'benchmark'
    assert [call['benchmark'] for call in runtime.chat_calls()] == [True]
    (payload,) = _payloads(db_session)
    assert payload['event_name'] == answer_events.ANSWER_COMPLETED
    _assert_benchmark(payload)
    assert payload['data']['index_version'] == 'idx-9'
    assert payload['answer_id'] == response.headers.get('X-Weave-Answer-Id', payload['answer_id'])
    if route in ('chat', 'chat_stream'):
        message = db_session.scalar(select(Message).where(Message.role == MessageRole.ASSISTANT))
        assert (message.benchmark_run_id, message.benchmark_query_id) == (RUN, QUERY)
        assert str(message.answer_id) == payload['answer_id']


@pytest.mark.parametrize('route', CHAT_ROUTES)
def test_without_a_marker_a_turn_stays_a_production_answer(db_session, ingest, runtime, route):
    response = _call(route, _identity(ingest))

    assert response.status_code == 200
    assert 'X-Weave-Purpose' not in response.headers
    assert all('benchmark' not in call for call in runtime.chat_calls())
    (payload,) = _payloads(db_session)
    assert payload['purpose'] == 'production'
    assert 'run_id' not in payload and 'query_id' not in payload
    if route in ('chat', 'chat_stream'):
        message = db_session.scalar(select(Message).where(Message.role == MessageRole.ASSISTANT))
        assert (message.benchmark_run_id, message.benchmark_query_id) == (None, None)


@pytest.mark.parametrize('route', CHAT_ROUTES)
def test_a_turn_the_runtime_refuses_for_side_effects_is_422_and_a_failed_benchmark_answer(
    db_session, ingest, runtime, route
):
    runtime.reject = (422, 'benchmark_side_effects')

    response = _call(route, {**_identity(ingest), **MARKER})

    assert response.status_code == 422
    assert response.json() == {'detail': 'benchmark_side_effects'}
    assert response.headers['X-Weave-Purpose'] == 'benchmark'
    (payload,) = _payloads(db_session)
    assert payload['event_name'] == answer_events.ANSWER_FAILED
    _assert_benchmark(payload)
    assert payload['data']['error_code'] == 'runtime_rejected'
    assert payload['answer_id'] == response.headers['X-Weave-Answer-Id']
    assert _count(db_session, QualitySignalOutbox) == 0
    db_session.commit()
    assert db_session.scalar(select(Message).where(Message.role == MessageRole.ASSISTANT)) is None


@pytest.mark.parametrize('route', CHAT_ROUTES)
def test_an_error_after_the_marker_was_accepted_still_names_the_purpose(ingest, runtime, route):
    response = _call(route, {**_identity(ingest), **MARKER}, bot='bot-b')

    assert response.status_code == 403
    assert response.json() == {'detail': 'bot not available'}
    assert response.headers['X-Weave-Purpose'] == 'benchmark'


def test_benchmark_answers_outside_the_exported_spaces_are_not_exported(db_session, ingest, runtime, monkeypatch):
    monkeypatch.setattr(settings, 'quality_export_collections', ['faq'])

    response = _call('chat', {**_identity(ingest), **MARKER})

    assert response.status_code == 200
    assert _payloads(db_session) == []


def test_later_feedback_and_erasure_of_a_benchmark_answer_carry_its_marker(db_session, ingest, runtime):
    headers = _identity(ingest)
    body = _call('chat', {**headers, **MARKER}).json()

    assert client.put(
        f'/v1/messages/{body["message_id"]}/feedback', json={'rating': 'wrong', 'comment': 'falsch'}, headers=headers
    ).status_code == 200
    assert client.delete(f'/v1/messages/{body["message_id"]}/feedback', headers=headers).status_code == 204
    assert client.delete(f'/v1/conversations/{body["conversation_id"]}', headers=headers).status_code == 204

    payloads = _payloads(db_session)
    assert [payload['event_name'] for payload in payloads] == [answer_events.ERASURE_REQUESTED]
    erasure = payloads[0]
    _assert_benchmark(erasure)
    assert erasure['answer_id'] == body['answer_id']
    assert _count(db_session, QualitySignalOutbox) == 0


def test_feedback_events_of_a_benchmark_answer_carry_its_marker(db_session, ingest, runtime):
    headers = _identity(ingest)
    body = _call('chat', {**headers, **MARKER}).json()

    client.put(f'/v1/messages/{body["message_id"]}/feedback', json={'rating': 'helpful'}, headers=headers)
    client.delete(f'/v1/messages/{body["message_id"]}/feedback', headers=headers)

    payloads = _payloads(db_session)
    assert [payload['event_name'] for payload in payloads] == [
        answer_events.ANSWER_COMPLETED, answer_events.FEEDBACK_UPSERTED, answer_events.FEEDBACK_DELETED,
    ]
    for payload in payloads:
        _assert_benchmark(payload)
        assert payload['answer_id'] == body['answer_id']
    assert [payload['data']['revision'] for payload in payloads[1:]] == [1, 2]
    assert _count(db_session, QualitySignalOutbox) == 0


def test_feedback_on_a_production_answer_still_reaches_ingest(db_session, ingest, runtime):
    headers = _identity(ingest)
    body = _call('chat', headers).json()

    client.put(f'/v1/messages/{body["message_id"]}/feedback', json={'rating': 'wrong'}, headers=headers)

    assert _count(db_session, QualitySignalOutbox) == 1
    assert {payload['purpose'] for payload in _payloads(db_session)} == {'production'}


@pytest.mark.parametrize('route', ['chat', 'chat_stream'])
def test_an_unanswered_benchmark_turn_sends_no_knowledge_gap_signal(db_session, ingest, runtime, route):
    runtime.trace = UNANSWERED_TRACE
    headers = _identity(ingest)

    assert _call(route, {**headers, **MARKER}).status_code == 200
    assert _count(db_session, QualitySignalOutbox) == 0

    assert _call(route, headers).status_code == 200
    assert _count(db_session, QualitySignalOutbox) == 1


def test_deleting_a_benchmark_conversation_retracts_no_ingest_signal(db_session, ingest, runtime):
    runtime.trace = UNANSWERED_TRACE
    headers = _identity(ingest)
    body = _call('chat', {**headers, **MARKER}).json()

    assert client.delete(f'/v1/conversations/{body["conversation_id"]}', headers=headers).status_code == 204

    assert _count(db_session, QualitySignalOutbox) == 0


# --- search -------------------------------------------------------------------


def test_a_marked_search_names_its_purpose_and_index_version_and_keeps_no_statistics(db_session, ingest, retrieval):
    headers = _identity(ingest, log_search_questions=True)

    response = _call('search', {**headers, **MARKER})

    assert response.status_code == 200
    assert response.headers['X-Weave-Purpose'] == 'benchmark'
    assert response.json()['trace']['index_version'] == 'idx-9'
    assert retrieval.calls == ['/api/v1/search']
    assert _count(db_session, SearchEvent) == 0

    response = _call('search', headers)

    assert 'X-Weave-Purpose' not in response.headers
    assert _count(db_session, SearchEvent) == 1
    db_session.commit()
    assert db_session.scalar(select(SearchEvent.question)) is not None


def test_a_marked_search_cannot_be_rated_afterwards(db_session, ingest, retrieval):
    retrieval.answer = {'results': [{'text': 't', 'document_id': 'd', 'chunk_id': 1, 'collection': 'handbuch'}]}
    headers = _identity(ingest)
    request_id = _call('search', {**headers, **MARKER}).headers['X-Request-Id']

    feedback = {'hits': [{'rank': 1, 'rating': 'useful'}]}

    assert client.put(f'/v1/search/{request_id}/feedback', json=feedback, headers=headers).status_code == 404
    request_id = _call('search', headers).headers['X-Request-Id']
    assert client.put(f'/v1/search/{request_id}/feedback', json=feedback, headers=headers).status_code == 204
