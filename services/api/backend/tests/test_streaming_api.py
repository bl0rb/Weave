"""GET /v1/models, `"stream": true` on POST /v1/chat/completions, and
POST /v1/chat/stream -- all three against a mocked Weave-Runtime at the
actual HTTP TRANSPORT (`httpx.MockTransport`), the same level
tests/test_chat_e2e.py already mocks at (see that module's own docstring
for why: this proves runtime_client's real request-building, not just that
some inner function was called with the right arguments). The `runtime`
fixture and `_request_json` helper below are a deliberate, small
duplication of test_chat_e2e.py's own -- kept local rather than hoisted
into conftest.py so this module stays self-contained and that module's own
already-green tests are left untouched.
"""

import json
import uuid

import httpx
import pytest

from app.core import ratelimit
from app.core.ratelimit import FixedWindowRateLimiter
from app.models.models import Conversation, Message, MessageRole
from app.services import runtime_client
from tests.conftest import auth_headers, client, make_user_with_token


@pytest.fixture
def runtime(monkeypatch):
    """Install a MockTransport-backed httpx.Client for every client
    runtime_client._client() builds during this test -- see
    tests/test_chat_e2e.py's own `runtime` fixture, which this mirrors."""

    class _Runtime:
        def __init__(self) -> None:
            self.requests: list[httpx.Request] = []

        def handle(self, handler) -> None:
            def _recording_handler(request: httpx.Request) -> httpx.Response:
                self.requests.append(request)
                return handler(request)

            transport = httpx.MockTransport(_recording_handler)
            real_client_cls = httpx.Client

            def _patched_client_cls(*args, **kwargs):
                kwargs.setdefault('transport', transport)
                return real_client_cls(*args, **kwargs)

            monkeypatch.setattr(runtime_client.httpx, 'Client', _patched_client_cls)

    return _Runtime()


def _request_json(request: httpx.Request) -> dict:
    return json.loads(request.content)


def _sse_body(events: list[dict]) -> bytes:
    """Weave-Runtime's own SSE framing (contracts/internal-chat.md): one
    `data: <json>\\n\\n` line per event, nothing else."""
    return ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode('utf-8')


def _parse_sse_events(body: str) -> list[dict | str]:
    """The inverse of `_sse_body` above, for asserting on what a route
    actually sent -- `'[DONE]'` (OpenAI's own non-JSON sentinel line) is
    returned as the literal string `'[DONE]'` rather than attempted as
    JSON."""
    events: list[dict | str] = []
    for line in body.split('\n'):
        if not line.startswith('data: '):
            continue
        payload = line[len('data: ') :]
        events.append('[DONE]' if payload == '[DONE]' else json.loads(payload))
    return events


TRACE_EVENT = {
    'type': 'trace',
    'trace': {
        'intent': 'conversational',
        'confidence': 0.9,
        'needs_retrieval': False,
        'needs_tool': False,
        'retrieval': None,
        'model': 'fake-chat',
        'router_mode': 'rules',
        'timings_ms': {'router_ms': 0.5},
        'guard': None,
    },
}
SOURCES_EVENT = {'sources': [{'source': 'confluence', 'document_id': 'doc-1', 'chunk_id': 1}], 'type': 'sources'}
DONE_EVENT = {'type': 'done'}


def _done_for(db_session, response) -> dict:
    """The `done` event POST /v1/chat/stream forwards: Weave-Runtime's own,
    plus the persisted assistant message's id (`message_id`, additive)."""
    conversation_id = uuid.UUID(response.headers['x-conversation-id'])
    message = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id, Message.role == MessageRole.ASSISTANT)
        .one()
    )
    return {**DONE_EVENT, 'message_id': message.id}


# --- GET /v1/models ----------------------------------------------------------


def test_list_models_requires_authentication():
    response = client.get('/v1/models')
    assert response.status_code == 401


def test_list_models_lists_the_bots_from_the_runtime_registry(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='models-caller')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        # Only the bots this caller may chat with (ADR 0008).
        assert request.method == 'POST'
        assert request.url.path == '/internal/bots/visible'
        bots = [{'id': 'faq-bot', 'name': 'FAQ Bot'}, {'id': 'legal-support', 'name': 'Legal'}]
        return httpx.Response(200, json=bots)

    runtime.handle(handler)

    response = client.get('/v1/models', headers=auth_headers(raw_token))
    assert response.status_code == 200
    body = response.json()
    assert body['object'] == 'list'
    assert [entry['id'] for entry in body['data']] == ['faq-bot', 'legal-support']
    for entry in body['data']:
        assert entry['object'] == 'model'
        assert entry['owned_by'] == 'weave'
        assert isinstance(entry['created'], int)


def test_list_models_is_rate_limited(db_session, monkeypatch, runtime):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1))
    _, raw_token = make_user_with_token(db_session, username='models-ratelimited')
    db_session.commit()

    runtime.handle(lambda request: httpx.Response(200, json=[]))
    headers = auth_headers(raw_token)

    assert client.get('/v1/models', headers=headers).status_code == 200
    assert client.get('/v1/models', headers=headers).status_code == 429


# --- POST /v1/chat/completions, "stream": true --------------------------------


def test_chat_completions_stream_emits_openai_chunks_with_role_and_done(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='shim-stream', team='legal')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/internal/chat/stream'
        body = _sse_body(
            [
                TRACE_EVENT,
                {'type': 'delta', 'text': 'Hallo '},
                {'type': 'delta', 'text': 'Welt'},
                SOURCES_EVENT,
                DONE_EVENT,
            ]
        )
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/event-stream')

    events = _parse_sse_events(response.text)
    assert events[-1] == '[DONE]'
    chunks = events[:-1]

    # Every chunk shares the SAME id/model (a real OpenAI stream never
    # changes these mid-stream) and is a chat.completion.chunk.
    assert len({c['id'] for c in chunks}) == 1
    assert all(c['object'] == 'chat.completion.chunk' for c in chunks)
    assert all(c['model'] == 'legal-support' for c in chunks)

    # First chunk carries delta.role == 'assistant' (what OpenAI clients
    # key off to start a new assistant turn) -- no later chunk repeats it.
    assert chunks[0]['choices'][0]['delta']['role'] == 'assistant'
    assert chunks[0]['choices'][0]['delta']['content'] == 'Hallo '
    assert all('role' not in c['choices'][0]['delta'] for c in chunks[1:])

    # The two 'delta' events' text, concatenated in order, is the full
    # answer; finish_reason is null throughout except the final chunk.
    content_chunks = [c for c in chunks if c['choices'][0].get('finish_reason') is None]
    content_pieces = [c['choices'][0]['delta'].get('content') for c in content_chunks]
    assert ''.join(content_pieces) == 'Hallo Welt'
    assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'


def test_chat_completions_stream_silently_drops_status_events(db_session, runtime):
    """Rollout plan "Schritt 4": `_stream_openai_chunks`'s if/elif chain has
    no branch for `status` (deliberately, per its own docstring -- OpenAI's
    Chat-Completions stream shape has no chunk for a transient progress
    line) -- it must fall through with no `yield` at all, never surface as
    a malformed chunk, and never disturb the surrounding delta/done
    chunks."""
    _, raw_token = make_user_with_token(db_session, username='shim-stream-status', team='legal')
    db_session.commit()

    status_event = {'type': 'status', 'stage': 'answering', 'message': 'Antwort wird formuliert'}

    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_body(
            [TRACE_EVENT, status_event, {'type': 'delta', 'text': 'Hallo'}, SOURCES_EVENT, DONE_EVENT]
        )
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    assert events[-1] == '[DONE]'
    chunks = events[:-1]
    # No chunk carries anything derived from the status event -- exactly
    # the same two content/finish_reason chunks as a status-free stream.
    assert len(chunks) == 2
    assert chunks[0]['choices'][0]['delta']['content'] == 'Hallo'
    assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'


def test_chat_completions_stream_stops_without_done_on_an_upstream_error_event(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='shim-stream-error')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_body([TRACE_EVENT, {'type': 'delta', 'text': 'Teil'}, {'type': 'error', 'detail': 'LLM failed'}])
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    # No [DONE], no finish_reason='stop' chunk -- the stream just ends,
    # exactly like a real OpenAI backend dropping the connection would.
    # (finish_reason is None on every non-final chunk, so it's dropped
    # from the wire entirely by exclude_none=True -- see _sse_chunk.)
    assert '[DONE]' not in events
    assert all(e['choices'][0].get('finish_reason') is None for e in events)


def test_chat_completions_without_stream_is_unchanged(db_session, runtime):
    """Locks in that adding `stream` to OpenAIChatCompletionRequest didn't
    touch the existing one-shot JSON response for a request that omits it
    (the default, `stream=False`) -- same shape test_chat_e2e.py's own
    round-trip test already asserts on."""
    _, raw_token = make_user_with_token(db_session, username='shim-no-stream')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/internal/chat'  # NOT /internal/chat/stream
        return httpx.Response(
            200,
            json={
                'answer': 'Normale Antwort.',
                'sources': [],
                'trace': {
                    'intent': 'conversational',
                    'confidence': 0.9,
                    'needs_retrieval': False,
                    'needs_tool': False,
                    'retrieval': None,
                    'model': 'fake-chat',
                    'router_mode': 'rules',
                    'timings_ms': {'total_ms': 1.0},
                    'guard': None,
                },
            },
        )

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}]},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/json')
    body = response.json()
    assert body['object'] == 'chat.completion'
    assert body['choices'][0]['message'] == {'role': 'assistant', 'content': 'Normale Antwort.'}
    assert body['choices'][0]['finish_reason'] == 'stop'
    assert 'weave' not in body


def test_chat_completions_stream_is_rate_limited(db_session, monkeypatch, runtime):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1))
    _, raw_token = make_user_with_token(db_session, username='shim-stream-ratelimited')
    db_session.commit()

    runtime.handle(lambda request: httpx.Response(200, content=_sse_body([TRACE_EVENT, DONE_EVENT])))
    headers = auth_headers(raw_token)
    payload = {'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True}

    first = client.post('/v1/chat/completions', json=payload, headers=headers)
    assert first.status_code == 200

    second = client.post('/v1/chat/completions', json=payload, headers=headers)
    assert second.status_code == 429


# --- POST /v1/chat/stream (own UI) --------------------------------------------


def test_chat_stream_forwards_events_and_persists_the_assistant_message_once_at_done(db_session, runtime):
    user, raw_token = make_user_with_token(db_session, username='own-stream', team='legal')
    db_session.commit()

    sent_events = [
        TRACE_EVENT,
        {'type': 'delta', 'text': 'Hallo '},
        {'type': 'delta', 'text': 'Welt'},
        SOURCES_EVENT,
        DONE_EVENT,
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        # See test_chat_e2e.py::test_chat_sends_the_real_internal_chat_request_shape
        # for why /internal/conversation-title needs its own stubbed branch.
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        assert request.url.path == '/internal/chat/stream'
        return httpx.Response(200, content=_sse_body(sent_events), headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/event-stream')
    conversation_id = uuid.UUID(response.headers['x-conversation-id'])

    # Every runtime event is forwarded, unchanged, in order -- `done` is
    # not held back by the title, which follows as one extra event.
    assert _parse_sse_events(response.text) == [
        *sent_events[:-1],
        _done_for(db_session, response),
        {'type': 'title', 'title': 'Titel'},
    ]

    messages = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.id)
        .all()
    )
    assert len(messages) == 2
    assert messages[0].role == MessageRole.USER
    assert messages[0].content == 'Hi'
    assert messages[1].role == MessageRole.ASSISTANT
    assert messages[1].content == 'Hallo Welt'
    assert messages[1].sources == SOURCES_EVENT['sources']
    assert messages[1].trace == TRACE_EVENT['trace']

    conversation = db_session.get(Conversation, conversation_id)
    assert conversation.user_id == user.id
    assert conversation.title == 'Titel'


def test_chat_stream_persists_the_closing_trace_event(db_session, runtime):
    # Weave-Runtime sends a second, complete `trace` right before
    # `sources`; the stored message keeps that one, not the opening one.
    _user, raw_token = make_user_with_token(db_session, username='closing-trace', team='legal')
    db_session.commit()
    closing = {'type': 'trace', 'trace': {**TRACE_EVENT['trace'], 'timings_ms': {'router_ms': 1.0, 'total_ms': 9.0}}}
    sent_events = [TRACE_EVENT, {'type': 'delta', 'text': 'Hallo'}, closing, SOURCES_EVENT, DONE_EVENT]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        return httpx.Response(200, content=_sse_body(sent_events), headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    assert _parse_sse_events(response.text)[:4] == sent_events[:4]
    conversation_id = uuid.UUID(response.headers['x-conversation-id'])
    assistant = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id, Message.role == MessageRole.ASSISTANT)
        .one()
    )
    assert assistant.trace == closing['trace']


def test_chat_stream_continue_search_turn_keeps_the_suggestions_for_a_reload(db_session, runtime):
    # "Weitersuchen": no collections filter, continue_search forwarded; the
    # closing trace's suggestions are stored with the message and replayed.
    _user, raw_token = make_user_with_token(db_session, username='continue-search', team='legal')
    db_session.commit()
    suggestions = {'follow_ups': ['Ab wann gilt die Frist?'], 'open_questions': ['Wer unterschreibt die Kündigung?']}
    closing = {'type': 'trace', 'trace': {**TRACE_EVENT['trace'], 'suggestions': suggestions}}
    sent_events = [TRACE_EVENT, {'type': 'delta', 'text': 'Antwort'}, closing, SOURCES_EVENT, DONE_EVENT]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        return httpx.Response(200, content=_sse_body(sent_events), headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream',
        json={'bot_id': 'legal-support', 'message': 'Wer unterschreibt die Kündigung?', 'continue_search': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    stream_request = next(r for r in runtime.requests if r.url.path == '/internal/chat/stream')
    payload = json.loads(stream_request.content)
    assert payload['continue_search'] is True and 'collections' not in payload

    conversation_id = response.headers['x-conversation-id']
    stored = client.get(f'/v1/conversations/{conversation_id}', headers=auth_headers(raw_token)).json()
    assert stored['messages'][-1]['trace']['suggestions'] == suggestions


def test_chat_stream_omits_continue_search_unless_requested(db_session, runtime):
    _user, raw_token = make_user_with_token(db_session, username='no-continue-search', team='legal')
    db_session.commit()
    runtime.handle(lambda request: httpx.Response(
        200, content=_sse_body([TRACE_EVENT, DONE_EVENT]), headers={'content-type': 'text/event-stream'},
    ))

    client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token))
    stream_request = next(r for r in runtime.requests if r.url.path == '/internal/chat/stream')
    assert 'continue_search' not in json.loads(stream_request.content)


def test_chat_stream_sends_no_title_event_when_title_generation_fails(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='own-stream-notitle')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(503)
        return httpx.Response(
            200, content=_sse_body([TRACE_EVENT, DONE_EVENT]), headers={'content-type': 'text/event-stream'}
        )

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    assert _parse_sse_events(response.text) == [TRACE_EVENT, _done_for(db_session, response)]
    conversation = db_session.get(Conversation, uuid.UUID(response.headers['x-conversation-id']))
    assert conversation.title == 'Hi'  # the first-message fallback stays


def test_chat_stream_forwards_an_unrecognized_status_event_verbatim(db_session, runtime):
    """Rollout plan "Schritt 4 -- Administration und Streaming": a `status`
    progress event is new to this gateway, but `_stream_and_persist`'s own
    if/elif chain only special-cases the event types it needs for
    persistence -- every other type, including `status`, falls straight
    through to the unconditional `yield _sse_line(event)`, unchanged and
    un-persisted, exactly like contracts/internal-chat.md's own additive-
    event-type versioning rule promises."""
    user, raw_token = make_user_with_token(db_session, username='own-stream-status', team='legal')
    db_session.commit()

    status_event = {
        'type': 'status', 'stage': 'researching', 'agent_id': 'it-support',
        'agent_name': 'IT Support', 'state': None, 'message': 'IT Support wird durchsucht',
    }
    sent_events = [TRACE_EVENT, status_event, {'type': 'delta', 'text': 'Hallo'}, SOURCES_EVENT, DONE_EVENT]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        assert request.url.path == '/internal/chat/stream'
        return httpx.Response(200, content=_sse_body(sent_events), headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    assert _parse_sse_events(response.text) == [
        *sent_events[:-1],
        _done_for(db_session, response),
        {'type': 'title', 'title': 'Titel'},
    ]

    conversation_id = uuid.UUID(response.headers['x-conversation-id'])
    messages = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.id)
        .all()
    )
    # The status event is forwarded but never persisted -- only the two
    # ordinary turn messages exist.
    assert len(messages) == 2
    assert messages[1].content == 'Hallo'


def test_chat_stream_forwards_a_collections_filter_in_the_real_request_body(db_session, runtime):
    """Same ChatRequest.collections contract as POST /v1/chat (see
    tests/test_chat_e2e.py's own version of this assertion) -- must reach
    Weave-Runtime's `/internal/chat/stream` request body exactly the same
    way on the streaming path."""
    user, raw_token = make_user_with_token(db_session, username='own-stream-with-filter', team='legal')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        assert request.url.path == '/internal/chat/stream'
        assert json.loads(request.content)['collections'] == ['legal-internal']
        return httpx.Response(200, content=_sse_body([DONE_EVENT]), headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream',
        json={'bot_id': 'legal-support', 'message': 'Hi', 'collections': ['legal-internal']},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200


def test_chat_stream_aborted_mid_stream_persists_no_assistant_message(db_session, runtime):
    """The runtime connection ends after a `trace` and one `delta` --
    neither `done` nor `error` ever arrives, exactly the shape a genuinely
    dropped connection has (see app/api/chat.py's `_stream_and_persist` own
    docstring, case 3). The already-persisted user message must survive;
    no assistant message may ever appear for this turn."""
    user, raw_token = make_user_with_token(db_session, username='own-stream-abort')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_body([TRACE_EVENT, {'type': 'delta', 'text': 'Angefangene Antwort'}])
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    assert events == [TRACE_EVENT, {'type': 'delta', 'text': 'Angefangene Antwort'}]

    messages = db_session.query(Message).join(Conversation).filter(Conversation.user_id == user.id).all()
    assert len(messages) == 1
    assert messages[0].role == MessageRole.USER
    assert messages[0].content == 'Hi'


def test_chat_stream_upstream_error_event_persists_no_assistant_message(db_session, runtime):
    user, raw_token = make_user_with_token(db_session, username='own-stream-error')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_body([TRACE_EVENT, {'type': 'delta', 'text': 'Teil'}, {'type': 'error', 'detail': 'LLM failed'}])
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    events = _parse_sse_events(response.text)
    assert events[-1] == {'type': 'error', 'detail': 'LLM failed'}

    messages = db_session.query(Message).join(Conversation).filter(Conversation.user_id == user.id).all()
    assert len(messages) == 1
    assert messages[0].role == MessageRole.USER


def _stored_turns(db_session, conversation_id) -> list[tuple[MessageRole, str]]:
    db_session.expire_all()
    rows = db_session.query(Message).filter(Message.conversation_id == conversation_id).order_by(Message.id).all()
    return [(m.role, m.content) for m in rows]


def test_chat_stream_retry_reuses_the_unanswered_user_message(db_session, runtime):
    user, raw_token = make_user_with_token(db_session, username='own-stream-retry')
    db_session.commit()
    answers = iter([
        _sse_body([TRACE_EVENT, {'type': 'error', 'detail': 'LLM failed'}]),
        _sse_body([TRACE_EVENT, {'type': 'delta', 'text': 'Antwort'}, DONE_EVENT]),
    ])
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith('/chat/stream'):
            sent.append(_request_json(request))
            return httpx.Response(200, content=next(answers), headers={'content-type': 'text/event-stream'})
        return httpx.Response(500)  # title generation: not part of this test

    runtime.handle(handler)

    first = client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token))
    conversation_id = first.headers['x-conversation-id']
    second = client.post(
        '/v1/chat/stream',
        json={'bot_id': 'legal-support', 'message': 'Hi', 'conversation_id': conversation_id},
        headers=auth_headers(raw_token),
    )

    assert second.status_code == 200
    assert _stored_turns(db_session, uuid.UUID(conversation_id)) == [
        (MessageRole.USER, 'Hi'), (MessageRole.ASSISTANT, 'Antwort'),
    ]
    assert sent[1]['message'] == 'Hi' and sent[1]['history'] == []


def test_chat_fallback_after_a_failed_stream_reuses_the_user_message(db_session, runtime):
    """What the chat client does when POST /v1/chat/stream answers 5xx
    before streaming (gateway_unreachable): the same body once more over
    POST /v1/chat. On an existing conversation the stream request already
    stored the question; the fallback must not store it again."""
    user, raw_token = make_user_with_token(db_session, username='own-stream-fallback')
    db_session.commit()
    stream_up = iter([True, False])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith('/chat/stream'):
            if not next(stream_up):
                return httpx.Response(503, json={'detail': 'retrieval down'})
            body = _sse_body([TRACE_EVENT, {'type': 'delta', 'text': 'Erste'}, DONE_EVENT])
            return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})
        if request.url.path == '/internal/chat':
            return httpx.Response(200, json={'answer': 'Zweite', 'sources': [], 'trace': TRACE_EVENT['trace']})
        return httpx.Response(500)  # title generation: not part of this test

    runtime.handle(handler)

    first = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Erste Frage'}, headers=auth_headers(raw_token),
    )
    conversation_id = first.headers['x-conversation-id']
    body = {'bot_id': 'legal-support', 'message': 'Zweite Frage', 'conversation_id': conversation_id}
    failed = client.post('/v1/chat/stream', json=body, headers=auth_headers(raw_token))
    assert failed.status_code == 502
    fallback = client.post('/v1/chat', json=body, headers=auth_headers(raw_token))

    assert fallback.status_code == 200, fallback.text
    assert _stored_turns(db_session, uuid.UUID(conversation_id)) == [
        (MessageRole.USER, 'Erste Frage'), (MessageRole.ASSISTANT, 'Erste'),
        (MessageRole.USER, 'Zweite Frage'), (MessageRole.ASSISTANT, 'Zweite'),
    ]


def test_chat_stream_returns_404_before_streaming_for_an_unknown_conversation(db_session, runtime):
    """A pre-stream failure (conversation resolution here; the same holds
    for a RuntimeUnavailable/RuntimeRejected before any SSE byte is sent)
    must be a normal HTTP status, never an in-band SSE event -- Weave-Runtime
    never gets called at all."""
    _, raw_token = make_user_with_token(db_session, username='own-stream-404')
    db_session.commit()

    def _unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError('Weave-Runtime must never be called when conversation resolution fails')

    runtime.handle(_unexpected)

    response = client.post(
        '/v1/chat/stream',
        json={'bot_id': 'legal-support', 'message': 'Hi', 'conversation_id': str(uuid.uuid4())},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 404
    assert not response.headers['content-type'].startswith('text/event-stream')


def test_chat_stream_route_is_rate_limited(db_session, monkeypatch, runtime):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1))
    _, raw_token = make_user_with_token(db_session, username='own-stream-ratelimited')
    db_session.commit()

    runtime.handle(lambda request: httpx.Response(200, content=_sse_body([TRACE_EVENT, DONE_EVENT])))
    headers = auth_headers(raw_token)

    first = client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'eins'}, headers=headers)
    assert first.status_code == 200

    second = client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'zwei'}, headers=headers)
    assert second.status_code == 429


def test_chat_stream_requires_authentication():
    response = client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'hi'})
    assert response.status_code == 401


# --- Keepalive comment lines (DESIGN item 3) ----------------------------------
#
# Weave-Runtime sends a `': keepalive\n\n'` SSE comment line (not a `data:`
# event) while an n8n agent flow behind a bot is still running with nothing
# new to say yet. runtime_client._iter_chat_stream_events turns each one
# into a synthetic `{"type": "keepalive"}` marker; both consumers of that
# iterator (this gateway's own /v1/chat/stream and the OpenAI-compatible
# /v1/chat/completions shim) must re-emit their OWN `': keepalive\n\n'`
# comment line so a caller sitting behind a proxy with its own idle-read
# timeout stays alive too, and must not treat it as one of the five real
# ChatStreamEvent types (never persisted, never a delta, never terminal).


def _sse_body_with_keepalives(events: list[dict]) -> bytes:
    """Like `_sse_body` above, but with a `': keepalive\\n\\n'` comment line
    spliced in before every event -- exactly the framing Weave-Runtime's own
    stream uses while waiting on a slow n8n flow."""
    return ''.join(f': keepalive\n\ndata: {json.dumps(event)}\n\n' for event in events).encode('utf-8')


def test_iter_chat_stream_events_turns_comment_lines_into_a_keepalive_marker(runtime):
    """Unit-level check directly on runtime_client.chat_stream(), independent
    of either HTTP route above -- the marker exists at the SOURCE of the
    iterator, not something a route invents itself."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_sse_body_with_keepalives([TRACE_EVENT, DONE_EVENT]),
            headers={'content-type': 'text/event-stream'},
        )

    runtime.handle(handler)

    events = list(
        runtime_client.chat_stream(bot_id='legal-support', message='Hi', history=[], user={'id': 'u1', 'team': None})
    )
    assert events == [{'type': 'keepalive'}, TRACE_EVENT, {'type': 'keepalive'}, DONE_EVENT]


def test_chat_stream_route_relays_keepalive_comment_lines(db_session, runtime):
    """POST /v1/chat/stream must forward Weave-Runtime's keepalive comment
    lines as its OWN `': keepalive\\n\\n'` comment lines, and must not
    persist an assistant message from them or count them as `done`/`error`."""
    user, raw_token = make_user_with_token(db_session, username='own-stream-keepalive')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        assert request.url.path == '/internal/chat/stream'
        body = _sse_body_with_keepalives([TRACE_EVENT, {'type': 'delta', 'text': 'Hallo'}, SOURCES_EVENT, DONE_EVENT])
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200
    assert response.text.count(': keepalive\n\n') == 4
    # The five real events still come through unchanged, in order, once the
    # keepalive comment lines are stripped out by `_parse_sse_events` (which
    # only ever looks at `data:` lines).
    assert _parse_sse_events(response.text) == [
        TRACE_EVENT,
        {'type': 'delta', 'text': 'Hallo'},
        SOURCES_EVENT,
        _done_for(db_session, response),
        {'type': 'title', 'title': 'Titel'},
    ]

    messages = db_session.query(Message).join(Conversation).filter(Conversation.user_id == user.id).all()
    assert len(messages) == 2
    assistant_message = next(m for m in messages if m.role == MessageRole.ASSISTANT)
    assert assistant_message.content == 'Hallo'  # keepalives never leaked into the persisted answer text


def test_chat_completions_stream_tolerates_keepalive_comment_lines(db_session, runtime):
    """The OpenAI-compatible shim must also pass keepalives through as its
    own SSE comment lines (spec-legal; OpenAI clients ignore comments) and
    must not let one break the delta/done chunk translation around it."""
    _, raw_token = make_user_with_token(db_session, username='shim-stream-keepalive')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_body_with_keepalives([TRACE_EVENT, {'type': 'delta', 'text': 'Hallo'}, SOURCES_EVENT, DONE_EVENT])
        return httpx.Response(200, content=body, headers={'content-type': 'text/event-stream'})

    runtime.handle(handler)

    response = client.post(
        '/v1/chat/completions',
        json={'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert response.text.count(': keepalive\n\n') == 4

    events = _parse_sse_events(response.text)
    assert events[-1] == '[DONE]'
    chunks = events[:-1]
    content_pieces = [c['choices'][0]['delta'].get('content') for c in chunks if c['choices'][0]['delta'].get('content')]
    assert ''.join(content_pieces) == 'Hallo'
    assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'


# --- chat_read_timeout_seconds (DESIGN item 3) --------------------------------


def test_chat_uses_the_dedicated_chat_read_timeout_not_the_default_http_read_timeout(db_session, monkeypatch, runtime):
    """runtime_client.chat() (POST /internal/chat, the blocking call) must
    build its httpx.Client with `settings.chat_read_timeout_seconds` as the
    read timeout -- deliberately NOT `http_read_timeout_seconds`, which
    every other call this client makes (list_bots/get_bot/
    conversation-title; chat_stream() shares chat()'s timeout) still uses
    unchanged, since a long-running n8n agent flow behind a blocking chat
    turn can take far longer than that default 10s."""
    from app.core.config import settings

    monkeypatch.setattr(settings, 'chat_read_timeout_seconds', 12345.0)
    _, raw_token = make_user_with_token(db_session, username='chat-timeout-caller', team='legal')
    db_session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/internal/conversation-title':
            return httpx.Response(200, json={'title': 'Titel'})
        assert request.url.path == '/internal/chat'
        return httpx.Response(200, json={'answer': 'Hi.', 'sources': [], 'trace': None})

    runtime.handle(handler)  # installs the MockTransport-backed Client first

    seen_timeouts: list[httpx.Timeout] = []
    mock_transport_client_cls = runtime_client.httpx.Client  # already patched by `runtime` above

    def _recording_client_cls(*args, **kwargs):
        seen_timeouts.append(kwargs.get('timeout'))
        return mock_transport_client_cls(*args, **kwargs)

    monkeypatch.setattr(runtime_client.httpx, 'Client', _recording_client_cls)

    response = client.post('/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token))
    assert response.status_code == 200

    chat_timeout = next(t for t in seen_timeouts if t.read == 12345.0)
    assert chat_timeout.read == 12345.0
    # The conversation-title call right after it is a DIFFERENT `_post`
    # call with no override -- it must still get the unchanged default.
    assert any(t.read == runtime_client.settings.http_read_timeout_seconds for t in seen_timeouts)


# --- answer notices (Source.notice lifted to answer metadata) -----------------

FLAGGED_SOURCES = [
    {'source': 'confluence', 'document_id': 'doc-1', 'chunk_id': 1, 'collection': 'intern', 'notice': 'Nur intern', 'ref': 1},
    {'source': 'confluence', 'document_id': 'doc-2', 'chunk_id': 1, 'collection': 'intern', 'notice': 'Nur intern', 'ref': 3},
    {'source': 'upload', 'document_id': 'doc-3', 'chunk_id': 1, 'collection': 'public', 'notice': None, 'ref': 2},
]
FLAGGED_SPACES = [
    {'collection': 'intern', 'refs': [1, 3], 'notice': 'Nur intern'},
    {'collection': 'public', 'refs': [2], 'notice': None},
]


def _flagged_runtime(request: httpx.Request) -> httpx.Response:
    if request.url.path == '/internal/conversation-title':
        return httpx.Response(200, json={'title': 'Titel'})
    if request.url.path == '/internal/chat/stream':
        events = [TRACE_EVENT, {'type': 'delta', 'text': 'Antwort'}, {'type': 'sources', 'sources': FLAGGED_SOURCES}, DONE_EVENT]
        return httpx.Response(200, content=_sse_body(events), headers={'content-type': 'text/event-stream'})
    return httpx.Response(200, json={'answer': 'Antwort', 'sources': FLAGGED_SOURCES, 'trace': TRACE_EVENT['trace']})


def test_chat_and_conversation_carry_the_answer_notices(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='notice-chat', team='legal')
    db_session.commit()
    runtime.handle(_flagged_runtime)

    response = client.post('/v1/chat', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token))
    assert response.status_code == 200
    assert response.json()['notices'] == ['Nur intern']
    assert response.json()['knowledge_spaces'] == FLAGGED_SPACES

    conversation = client.get(f"/v1/conversations/{response.json()['conversation_id']}", headers=auth_headers(raw_token)).json()
    assert [message['notices'] for message in conversation['messages']] == [[], ['Nur intern']]
    assert [message['knowledge_spaces'] for message in conversation['messages']] == [[], FLAGGED_SPACES]

    streamed = client.post('/v1/chat/stream', json={'bot_id': 'legal-support', 'message': 'Hi'}, headers=auth_headers(raw_token))
    sources_event = next(event for event in _parse_sse_events(streamed.text) if event['type'] == 'sources')
    assert sources_event['notices'] == ['Nur intern']
    assert sources_event['knowledge_spaces'] == FLAGGED_SPACES


def test_chat_completions_carry_the_answer_notices_under_weave(db_session, runtime):
    _, raw_token = make_user_with_token(db_session, username='notice-openai', team='legal')
    db_session.commit()
    runtime.handle(_flagged_runtime)
    request = {'model': 'legal-support', 'messages': [{'role': 'user', 'content': 'Hi'}]}

    body = client.post('/v1/chat/completions', json=request, headers=auth_headers(raw_token)).json()
    assert body['weave'] == {'notices': ['Nur intern'], 'knowledge_spaces': FLAGGED_SPACES}

    chunks = _parse_sse_events(
        client.post('/v1/chat/completions', json={**request, 'stream': True}, headers=auth_headers(raw_token)).text
    )[:-1]
    assert chunks[-1]['choices'][0]['finish_reason'] == 'stop'
    assert chunks[-1]['weave'] == {'notices': ['Nur intern'], 'knowledge_spaces': FLAGGED_SPACES}
    assert all('weave' not in chunk for chunk in chunks[:-1])


def test_answer_metadata_only_for_flagged_or_mixed_answers():
    from app.services.notices import answer_metadata

    one_space = [{'collection': 'public', 'ref': 1}, {'collection': 'public', 'ref': 2}]
    assert answer_metadata(one_space) == {}
    mixed = [{'collection': 'public', 'ref': 1}, {'collection': 'hr'}]
    assert answer_metadata(mixed) == {
        'notices': [],
        'knowledge_spaces': [
            {'collection': 'public', 'refs': [1], 'notice': None},
            {'collection': 'hr', 'refs': [], 'notice': None},
        ],
    }


def test_uncited_sources_name_no_knowledge_space_but_keep_their_notice():
    from app.services.notices import answer_metadata

    # The answer cites none of them (Weave-Runtime's `Source.uncited`): it
    # does not draw on their spaces, while a space's notice still applies.
    uncited = [
        {'collection': 'claude-wissen', 'uncited': True},
        {'collection': 'tierversicherung', 'uncited': True, 'notice': 'Nur intern'},
    ]
    assert answer_metadata(uncited) == {'notices': ['Nur intern'], 'knowledge_spaces': []}
