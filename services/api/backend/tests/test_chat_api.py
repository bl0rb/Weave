"""POST /v1/chat -- the real chat turn (app/api/chat.py), against a mocked
Weave-Runtime. Mocked at `app.services.runtime_client.chat` -- app/api/chat.py
imports the module (`from app.services import runtime_client`) and calls
`runtime_client.chat(...)`, so patching that module attribute is visible
regardless of which module patches it, same reasoning as
tests/test_ratelimit.py's own note on patching origin vs. call site.
"""

import uuid

import pytest

from app.core import ratelimit
from app.core.config import settings
from app.core.ratelimit import FixedWindowRateLimiter
from app.models.models import Conversation, Message, MessageRole
from app.services.ingest_identity import IngestIdentity
from tests.conftest import auth_headers, client, make_user_with_token


def _stub_ingest_identity_refresh(monkeypatch, *, team: str | None) -> None:
    """An Ingest-provisioned User (namespaced `oidc_subject`) has its team/
    admin bit re-fetched from Weave-Ingest on every authenticated request
    (app/core/auth.py's `_refresh_ingest_identity`) -- stub the fetch so a
    test User can authenticate without a real Weave-Ingest to call."""
    monkeypatch.setattr(
        'app.core.auth.fetch_identity',
        lambda subject: IngestIdentity(subject=subject, username='ignored', email='', team=team, is_admin=False),
    )


class _RecordingChat:
    """Stands in for runtime_client.chat(): records every call it receives
    (for asserting what app/api/chat.py sent) and either returns a fixed
    result or raises a fixed exception."""

    def __init__(self, *, result: dict | None = None, error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self._result = result
        self._error = error

    def __call__(
        self, *, bot_id: str, message: str, history: list[dict], user: dict, collections: list[str] | None = None,
        llm_endpoint: str | None = None, continue_search: bool = False, benchmark: bool = False,
    ) -> dict:
        self.calls.append(
            {'bot_id': bot_id, 'message': message, 'history': history, 'user': user, 'collections': collections,
             'llm_endpoint': llm_endpoint, 'continue_search': continue_search, 'benchmark': benchmark}
        )
        if self._error is not None:
            raise self._error
        return self._result


def _seed_conversation(db_session, *, user_id, bot_id: str = 'faq-bot') -> Conversation:
    conversation = Conversation(user_id=user_id, bot_id=bot_id, title='Erste Frage', chat_channel=False)
    db_session.add(conversation)
    db_session.flush()
    db_session.add_all(
        [
            Message(conversation_id=conversation.id, role=MessageRole.USER, content='Erste Frage'),
            Message(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                content='Erste Antwort',
                sources=[{'text': 'alte-quelle'}],
                trace={'timings_ms': {'total': 1}},
            ),
        ]
    )
    db_session.commit()
    return conversation


def test_chat_requires_authentication():
    response = client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'hi'})
    assert response.status_code == 401


def test_chat_with_new_conversation_persists_the_turn_and_returns_the_answer(db_session, monkeypatch):
    user, raw_token = make_user_with_token(db_session, username='chat-new', team='Support')
    db_session.commit()  # release make_user_with_token's own read snapshot before the request writes

    recorder = _RecordingChat(
        result={
            'answer': 'Setz dein VPN-Passwort im Self-Service-Portal zurueck.',
            'sources': [{'document_id': str(uuid.uuid4()), 'text': 'VPN-FAQ'}],
            'trace': {'timings_ms': {'total': 12}},
        }
    )
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Wie setze ich mein VPN-Passwort zurueck?'},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    body = response.json()
    assert body['answer'] == 'Setz dein VPN-Passwort im Self-Service-Portal zurueck.'
    assert body['sources'][0]['text'] == 'VPN-FAQ'
    assert body['trace']['timings_ms']['total'] == 12
    conversation_id = uuid.UUID(body['conversation_id'])

    # A brand-new conversation has no prior turns -- history must be empty,
    # and the just-sent message must never appear inside it too.
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call['bot_id'] == 'faq-bot'
    assert call['message'] == 'Wie setze ich mein VPN-Passwort zurueck?'
    assert call['history'] == []
    assert call['user'] == {'id': str(user.id), 'team': 'Support', 'teams': ['Support'], 'is_admin': False}
    # No `collections` in the request body -- app/api/chat.py must forward
    # exactly that absence (None), not invent a filter that was never asked
    # for. See test_chat_forwards_a_collections_filter_to_runtime below for
    # the "filter was requested" counterpart.
    assert call['collections'] is None

    conversation = db_session.get(Conversation, conversation_id)
    assert conversation is not None
    assert conversation.user_id == user.id
    assert conversation.bot_id == 'faq-bot'
    assert conversation.title == 'Wie setze ich mein VPN-Passwort zurueck?'

    messages = db_session.query(Message).filter(Message.conversation_id == conversation_id).order_by(Message.id).all()
    assert len(messages) == 2
    assert messages[0].role == MessageRole.USER
    assert messages[0].content == 'Wie setze ich mein VPN-Passwort zurueck?'
    assert messages[1].role == MessageRole.ASSISTANT
    assert messages[1].sources[0]['text'] == 'VPN-FAQ'
    assert messages[1].trace['timings_ms']['total'] == 12


def test_chat_forwards_the_callers_ingest_subject_to_runtime(db_session, monkeypatch):
    """A User provisioned via the Weave-Ingest handoff (app/api/auth.py's
    `_provision_ingest_user`) carries a namespaced `oidc_subject`
    (`weave-ingest:<id>`) -- app/api/chat.py must resolve it back to the
    real Weave-Ingest id (app/services/ingest_identity.ingest_subject) and
    forward it as `subject`, for Weave-Runtime to pass on to Weave-
    Retrieval's per-person Collections grants."""
    user, raw_token = make_user_with_token(
        db_session, username='chat-ingest-user', team='Support', oidc_subject='weave-ingest:ingest-user-id-1'
    )
    db_session.commit()
    _stub_ingest_identity_refresh(monkeypatch, team='Support')

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo'}, headers=auth_headers(raw_token)
    )

    assert response.status_code == 200
    assert recorder.calls[0]['user'] == {
        'id': str(user.id),
        'team': 'Support',
        'teams': ['Support'],
        'is_admin': False,
        'subject': 'ingest-user-id-1',
    }


def test_chat_omits_subject_for_a_non_ingest_user(db_session, monkeypatch):
    """A plain/local user (no `oidc_subject`, or one from a directly-
    configured OIDC provider rather than the Weave-Ingest handoff) has no
    known Weave-Ingest id -- `subject` must be OMITTED entirely, not sent
    as `None`, so Weave-Runtime's own forwarding logic can tell "unknown"
    apart from an explicit empty value."""
    user, raw_token = make_user_with_token(db_session, username='chat-local-user', team='Support')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo'}, headers=auth_headers(raw_token)
    )

    assert response.status_code == 200
    assert 'subject' not in recorder.calls[0]['user']


def test_chat_forwards_a_collections_filter_to_runtime(db_session, monkeypatch):
    """ChatRequest.collections (app/schemas/chat.py) reaches
    runtime_client.chat() verbatim -- see that contract's own docstring:
    this is ALWAYS a further restriction on this caller's own read-
    authority, resolved entirely on Weave-Runtime's side, never a grant
    Weave-API itself interprets or narrows here."""
    user, raw_token = make_user_with_token(db_session, username='chat-with-filter', team='Support')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Wo steht das?', 'collections': ['handbuch', 'hr-policies']},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert len(recorder.calls) == 1
    assert recorder.calls[0]['collections'] == ['handbuch', 'hr-policies']



def test_chat_forwards_the_users_llm_endpoint_choice(db_session, monkeypatch):
    _, raw_token = make_user_with_token(db_session, username='chat-with-endpoint')
    db_session.commit()
    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo', 'llm_endpoint': 'tools-llm'}, headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert recorder.calls[0]['llm_endpoint'] == 'tools-llm'
    assert recorder.calls[0]['continue_search'] is False


def test_chat_forwards_a_continue_search_turn(db_session, monkeypatch):
    """"Weitersuchen": the chat sends the open question without a
    collections filter and with continue_search, both reach Weave-Runtime."""
    _, raw_token = make_user_with_token(db_session, username='chat-continue-search')
    db_session.commit()
    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Wer unterschreibt?', 'continue_search': True},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert recorder.calls[0]['continue_search'] is True
    assert recorder.calls[0]['collections'] is None

def test_chat_forwards_an_empty_collections_filter_distinctly_from_no_filter(db_session, monkeypatch):
    """`[]` ("match nothing") must reach runtime_client.chat() as `[]`, not
    silently collapsed into `None` ("no filter") -- the two are distinct
    values in the contract (ChatRequest.collections' own docstring)."""
    _, raw_token = make_user_with_token(db_session, username='chat-empty-filter')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Hallo?', 'collections': []},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert recorder.calls[0]['collections'] == []


def test_chat_with_existing_conversation_forwards_history_and_appends_the_new_turn(db_session, monkeypatch):
    user, raw_token = make_user_with_token(db_session, username='chat-existing')
    conversation = _seed_conversation(db_session, user_id=user.id)

    recorder = _RecordingChat(result={'answer': 'Zweite Antwort', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Zweite Frage', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    body = response.json()
    assert body['conversation_id'] == str(conversation.id)
    assert body['answer'] == 'Zweite Antwort'

    # The two pre-existing turns are forwarded as history, chronologically,
    # and the just-persisted new user message is NOT duplicated into it.
    assert len(recorder.calls) == 1
    assert recorder.calls[0]['message'] == 'Zweite Frage'
    assert recorder.calls[0]['history'] == [
        {'role': 'user', 'content': 'Erste Frage'},
        {'role': 'assistant', 'content': 'Erste Antwort', 'collections': ['__none__']},
    ]

    messages = (
        db_session.query(Message).filter(Message.conversation_id == conversation.id).order_by(Message.id).all()
    )
    assert len(messages) == 4
    assert messages[2].role == MessageRole.USER
    assert messages[2].content == 'Zweite Frage'
    assert messages[3].role == MessageRole.ASSISTANT
    assert messages[3].content == 'Zweite Antwort'

    # The title was set from the FIRST turn only -- a later turn must never
    # overwrite a name the user has since seen and recognised their
    # conversation by (app/services/conversations.py's append_message).
    db_session.refresh(conversation)
    assert conversation.title == 'Erste Frage'


def test_chat_cuts_long_stored_answers_to_the_runtime_history_cap(db_session, monkeypatch):
    # Weave-Runtime refuses history items over 32,000 characters with 422;
    # one long stored answer must not break every later turn.
    user, raw_token = make_user_with_token(db_session, username='chat-long-answer')
    conversation = _seed_conversation(db_session, user_id=user.id)
    db_session.add(Message(conversation_id=conversation.id, role=MessageRole.ASSISTANT, content='x' * 40_000))
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Weiter', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 200
    assert [len(turn['content']) for turn in recorder.calls[0]['history']] == [11, 13, 32_000]


def test_chat_on_another_users_conversation_returns_404(db_session, monkeypatch):
    owner, _ = make_user_with_token(db_session, username='chat-owner')
    conversation = _seed_conversation(db_session, user_id=owner.id)
    _, intruder_token = make_user_with_token(db_session, username='chat-intruder')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'should never be called', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Hallo?', 'conversation_id': str(conversation.id)},
        headers=auth_headers(intruder_token),
    )
    assert response.status_code == 404
    assert recorder.calls == []


def test_chat_on_conversation_with_a_different_bot_id_returns_409(db_session, monkeypatch):
    user, raw_token = make_user_with_token(db_session, username='chat-bot-mismatch')
    conversation = _seed_conversation(db_session, user_id=user.id, bot_id='faq-bot')

    recorder = _RecordingChat(result={'answer': 'should never be called', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'other-bot', 'message': 'Hallo?', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 409
    assert recorder.calls == []


def test_chat_returns_502_when_runtime_is_unavailable_but_keeps_the_user_message(db_session, monkeypatch):
    from app.services.runtime_client import RuntimeUnavailable

    user, raw_token = make_user_with_token(db_session, username='chat-runtime-down')
    db_session.commit()

    recorder = _RecordingChat(error=RuntimeUnavailable('Weave-Runtime unreachable: connection refused'))
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo?'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 502
    assert len(recorder.calls) == 1

    messages = db_session.query(Message).join(Conversation).filter(Conversation.user_id == user.id).all()
    assert len(messages) == 1
    assert messages[0].role == MessageRole.USER
    assert messages[0].content == 'Hallo?'
    assert messages[0].trace is None  # no {"error": ...} assistant turn was ever fabricated


@pytest.mark.parametrize('path', ['/v1/chat', '/v1/chat/stream'])
def test_a_failed_first_turn_names_its_new_conversation(db_session, monkeypatch, path):
    """The first turn of a new chat creates the conversation and stores the
    question before Weave-Runtime is called. When that call fails, the
    error still carries X-Conversation-Id, so the chat client's fallback
    and a later retry continue this conversation (the unanswered question
    is reused) instead of starting another one each time."""
    from app.services.runtime_client import RuntimeRejected, RuntimeUnavailable

    user, raw_token = make_user_with_token(db_session, username=f'chat-first-fail-{path.count("/")}')
    db_session.commit()
    target = 'app.services.runtime_client.chat_stream' if path.endswith('stream') else 'app.services.runtime_client.chat'

    def unavailable(**kwargs):
        raise RuntimeUnavailable('Weave-Runtime unreachable')

    monkeypatch.setattr(target, unavailable)
    response = client.post(path, json={'bot_id': 'faq-bot', 'message': 'Hallo?'}, headers=auth_headers(raw_token))
    assert response.status_code == 502
    conversation = _only_conversation_of(db_session, user)
    assert response.headers['X-Conversation-Id'] == str(conversation.id)

    def rejected(**kwargs):
        raise RuntimeRejected('bot not allowed', status_code=403, detail='bot not allowed')

    monkeypatch.setattr(target, rejected)
    response = client.post(
        path, json={'bot_id': 'faq-bot', 'message': 'Hallo?', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )
    assert response.status_code == 403
    assert response.headers['X-Conversation-Id'] == str(conversation.id)
    # Still one conversation with one question.
    assert _messages(db_session, conversation.id) == [(MessageRole.USER, 'Hallo?')]


def _messages(db_session, conversation_id) -> list[tuple[MessageRole, str]]:
    db_session.expire_all()
    rows = db_session.query(Message).filter(Message.conversation_id == conversation_id).order_by(Message.id).all()
    return [(m.role, m.content) for m in rows]


def _only_conversation_of(db_session, user) -> Conversation:
    return db_session.query(Conversation).filter(Conversation.user_id == user.id).one()


def test_chat_retry_after_502_reuses_the_unanswered_user_message(db_session, monkeypatch):
    """The chat client re-sends a turn whose stream failed (non-streaming
    fallback) and the user may press "retry": the unanswered question must
    not be stored a second time."""
    from app.services.runtime_client import RuntimeUnavailable

    user, raw_token = make_user_with_token(db_session, username='chat-retry-reuse')
    db_session.commit()
    monkeypatch.setattr(
        'app.services.runtime_client.chat', _RecordingChat(error=RuntimeUnavailable('Weave-Runtime unreachable')),
    )
    assert client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Hallo?'}, headers=auth_headers(raw_token)
    ).status_code == 502
    conversation = _only_conversation_of(db_session, user)

    recorder = _RecordingChat(result={'answer': 'Hallo zurück', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)
    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Hallo?', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )

    assert response.status_code == 200, response.text
    assert _messages(db_session, conversation.id) == [
        (MessageRole.USER, 'Hallo?'), (MessageRole.ASSISTANT, 'Hallo zurück'),
    ]
    # The reused question goes out once, as `message`, never also in history.
    assert recorder.calls[0]['message'] == 'Hallo?'
    assert recorder.calls[0]['history'] == []


def test_chat_same_question_after_an_answer_is_a_new_turn(db_session, monkeypatch):
    user, raw_token = make_user_with_token(db_session, username='chat-same-again')
    conversation = _seed_conversation(db_session, user_id=user.id)
    monkeypatch.setattr(
        'app.services.runtime_client.chat', _RecordingChat(result={'answer': 'Nochmal', 'sources': None, 'trace': None}),
    )

    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Erste Frage', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )

    assert response.status_code == 200, response.text
    assert _messages(db_session, conversation.id) == [
        (MessageRole.USER, 'Erste Frage'), (MessageRole.ASSISTANT, 'Erste Antwort'),
        (MessageRole.USER, 'Erste Frage'), (MessageRole.ASSISTANT, 'Nochmal'),
    ]


def test_chat_different_question_after_failed_turn_is_appended(db_session, monkeypatch):
    from app.services.runtime_client import RuntimeUnavailable

    user, raw_token = make_user_with_token(db_session, username='chat-retry-other')
    db_session.commit()
    monkeypatch.setattr(
        'app.services.runtime_client.chat', _RecordingChat(error=RuntimeUnavailable('Weave-Runtime unreachable')),
    )
    client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'Frage A'}, headers=auth_headers(raw_token))
    conversation = _only_conversation_of(db_session, user)

    recorder = _RecordingChat(result={'answer': 'Antwort B', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)
    response = client.post(
        '/v1/chat',
        json={'bot_id': 'faq-bot', 'message': 'Frage B', 'conversation_id': str(conversation.id)},
        headers=auth_headers(raw_token),
    )

    assert response.status_code == 200, response.text
    assert _messages(db_session, conversation.id) == [
        (MessageRole.USER, 'Frage A'), (MessageRole.USER, 'Frage B'), (MessageRole.ASSISTANT, 'Antwort B'),
    ]
    assert recorder.calls[0]['history'] == [{'role': 'user', 'content': 'Frage A'}]


def test_chat_passes_through_runtime_rejected_status_for_an_unknown_bot(db_session, monkeypatch):
    from app.services.runtime_client import RuntimeRejected

    user, raw_token = make_user_with_token(db_session, username='chat-unknown-bot')
    db_session.commit()

    recorder = _RecordingChat(
        error=RuntimeRejected(
            'Weave-Runtime rejected POST /internal/chat with HTTP 404',
            status_code=404,
            detail="Unknown bot_id 'no-such-bot'",
        )
    )
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post(
        '/v1/chat', json={'bot_id': 'no-such-bot', 'message': 'Hallo?'}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 404
    assert response.json()['detail'] == "Unknown bot_id 'no-such-bot'"

    # The user's own message still went to disk -- only the assistant turn never happened.
    messages = db_session.query(Message).join(Conversation).filter(Conversation.user_id == user.id).all()
    assert len(messages) == 1


def test_chat_route_is_rate_limited(db_session, monkeypatch):
    monkeypatch.setattr(ratelimit, 'rate_limiter', FixedWindowRateLimiter(limit=1))
    _, raw_token = make_user_with_token(db_session, username='chat-ratelimited')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)
    headers = auth_headers(raw_token)

    first = client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'eins'}, headers=headers)
    assert first.status_code == 200

    second = client.post('/v1/chat', json={'bot_id': 'faq-bot', 'message': 'zwei'}, headers=headers)
    assert second.status_code == 429


@pytest.mark.parametrize(
    'message',
    ['', 'x' * (settings.chat_message_max_length + 1)],
    ids=['too-short', 'too-long'],
)
def test_chat_message_length_validation_rejects_out_of_range_messages(db_session, message):
    _, raw_token = make_user_with_token(db_session, username='chat-bad-length')
    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': message}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 422


def test_chat_message_at_the_maximum_configured_length_is_accepted(db_session, monkeypatch):
    _, raw_token = make_user_with_token(db_session, username='chat-max-length')
    db_session.commit()

    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    message = 'x' * settings.chat_message_max_length
    response = client.post(
        '/v1/chat', json={'bot_id': 'faq-bot', 'message': message}, headers=auth_headers(raw_token)
    )
    assert response.status_code == 200


@pytest.mark.parametrize('bot_id', ['', 'b' * 256], ids=['empty', 'longer-than-the-column'])
def test_chat_rejects_a_bot_id_outside_the_column_bounds_before_persisting(db_session, monkeypatch, bot_id):
    # `conversations.bot_id` is VARCHAR(255). An unbounded id only
    # failed at the INSERT (a 500 on PostgreSQL); it must be a 422 up front.
    _, raw_token = make_user_with_token(db_session, username='chat-bad-bot-id')
    db_session.commit()
    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post('/v1/chat', json={'bot_id': bot_id, 'message': 'hallo'}, headers=auth_headers(raw_token))

    assert response.status_code == 422
    assert recorder.calls == []
    assert db_session.query(Conversation).count() == 0


def test_chat_accepts_a_bot_id_of_exactly_255_characters(db_session, monkeypatch):
    _, raw_token = make_user_with_token(db_session, username='chat-max-bot-id')
    db_session.commit()
    recorder = _RecordingChat(result={'answer': 'ok', 'sources': None, 'trace': None})
    monkeypatch.setattr('app.services.runtime_client.chat', recorder)

    response = client.post('/v1/chat', json={'bot_id': 'b' * 255, 'message': 'hallo'}, headers=auth_headers(raw_token))

    assert response.status_code == 200
    assert recorder.calls[0]['bot_id'] == 'b' * 255


def test_history_names_the_spaces_each_answer_rests_on():
    """Weave-Runtime shows an answer only to an LLM that may see its spaces
    (ADR 0011); an older one without sources may retell any earlier answer."""
    from types import SimpleNamespace

    from app.models.models import MessageRole
    from app.services.conversations import build_history

    def message(number, role, content, sources=None, trace=None):
        return SimpleNamespace(id=number, role=role, content=content, sources=sources, trace=trace)

    conversation = SimpleNamespace(messages=[
        message(1, MessageRole.ASSISTANT, 'Hallo'),
        message(2, MessageRole.ASSISTANT, 'Aus zwei', [{'collection': 'tier'}, {'collection': None}]),
        message(3, MessageRole.USER, 'Fasse zusammen'),
        message(4, MessageRole.ASSISTANT, 'Zusammenfassung', []),
        message(5, MessageRole.ASSISTANT, 'Aus Recht', [{'collection': 'recht'}]),
    ])
    history = build_history(conversation, limit=4)
    assert [turn.get('collections') for turn in history] == [['__none__', 'tier'], None, ['__none__', 'tier'], ['recht']]

    # What the LLM had before it counts, not only what it cited.
    conversation = SimpleNamespace(messages=[
        message(1, MessageRole.ASSISTANT, 'Älter', [{'collection': 'recht'}], {
            'retrieval': {'hits': [{'collection': 'tier', 'used': True}, {'collection': 'it', 'used': False}]},
        }),
        message(2, MessageRole.ASSISTANT, 'Beschreibung', [], {'content_spaces': ['tier']}),
        message(3, MessageRole.ASSISTANT, 'Abgebrochener Abschnitt', [{'collection': 'it'}], {
            'content_spaces': ['tier', 'it', '__none__'],
        }),
        message(4, MessageRole.ASSISTANT, 'Ohne Inhalte', [], {'content_spaces': []}),
    ])
    assert [turn['collections'] for turn in build_history(conversation, limit=9)] == [
        ['recht', 'tier'], ['tier'], ['__none__', 'it', 'tier'], [],
    ]
