import json
import threading
import uuid

import pytest
from sqlalchemy import event, func, select

from app.core.config import settings
from app.models.models import Conversation, Message, QualitySignalOutbox, User
from app.services import conversations, quality_signals, runtime_client
from tests.test_postgres_quality_export import (
    ANSWER,
    _chat,
    _delete_url,
    _started,
    caller,  # noqa: F401
    database,  # noqa: F401
)
from tests.test_quality_export import SOURCES, TRACE

pytestmark = pytest.mark.postgres

STREAM_EVENTS = [
    {'type': 'trace', 'trace': TRACE},
    {'type': 'delta', 'text': 'Antwort'},
    {'type': 'sources', 'sources': SOURCES},
    {'type': 'done'},
]


def _delete(caller, database, bulk=False) -> None:  # noqa: F811
    assert _started(lambda: caller.delete(_delete_url(database, bulk))).finish().status_code == 204


def _stream(caller, conversation_id=None):  # noqa: F811
    body = {'bot_id': 'hr-bot', 'message': 'Frage'}
    if conversation_id is not None:
        body['conversation_id'] = conversation_id
    response = caller.post('/v1/chat/stream', json=body)
    return response, [json.loads(line.removeprefix('data: ')) for line in response.text.splitlines() if line]


def _is_empty(database) -> bool:  # noqa: F811
    with database.session() as db:
        return not any(db.scalar(select(func.count()).select_from(model)) for model in (Conversation, Message))


@pytest.mark.parametrize('bulk', [False, True])
def test_a_conversation_deleted_while_its_title_is_generated_keeps_the_answer(
    database, caller, monkeypatch, bulk  # noqa: F811
):
    def title(**kwargs):
        _delete(caller, database, bulk)
        return 'Titel'

    monkeypatch.setattr(runtime_client, 'conversation_title', title)

    response = _chat(caller)

    assert response.status_code == 200
    assert response.json()['answer'] == 'Antwort'
    assert _is_empty(database)


def test_a_stream_sends_no_title_for_a_deleted_conversation(database, caller, monkeypatch):  # noqa: F811
    def title(**kwargs):
        _delete(caller, database)
        return 'Titel'

    monkeypatch.setattr(runtime_client, 'conversation_title', title)
    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: iter(STREAM_EVENTS))

    _, received = _stream(caller)

    assert [item['type'] for item in received] == ['trace', 'delta', 'sources', 'done']
    assert _is_empty(database)


@pytest.mark.parametrize('first_turn', [True, False])
def test_a_conversation_deleted_while_the_answer_is_generated_is_not_found(
    database, caller, monkeypatch, first_turn  # noqa: F811
):
    conversation_id = None if first_turn else _chat(caller).json()['conversation_id']

    def answer(**kwargs):
        _delete(caller, database)
        return ANSWER

    monkeypatch.setattr(runtime_client, 'chat', answer)

    response = _chat(caller, conversation_id)

    assert response.status_code == 404
    assert 'X-Conversation-Id' not in response.headers
    assert response.headers['X-Weave-Answer-Id']
    assert _is_empty(database)


@pytest.mark.parametrize('first_turn', [True, False])
def test_a_stream_reports_a_conversation_deleted_while_the_answer_is_generated(
    database, caller, monkeypatch, first_turn  # noqa: F811
):
    conversation_id = None if first_turn else _chat(caller).json()['conversation_id']

    def events(**kwargs):
        yield from STREAM_EVENTS[:-1]
        _delete(caller, database)
        yield STREAM_EVENTS[-1]

    monkeypatch.setattr(runtime_client, 'chat_stream', events)

    response, received = _stream(caller, conversation_id)

    assert [item['type'] for item in received] == ['trace', 'delta', 'sources', 'error']
    assert received[-1]['detail'] == f"Conversation {response.headers['X-Conversation-Id']} not found"
    assert _is_empty(database)


@pytest.mark.parametrize('path', ['/v1/chat', '/v1/chat/stream'])
@pytest.mark.parametrize('repeated', [False, True])
def test_a_conversation_deleted_while_the_question_is_stored_is_not_found(
    database, caller, monkeypatch, path, repeated  # noqa: F811
):
    conversation_id = _chat(caller).json()['conversation_id']
    if repeated:
        with database.session() as db:
            db.delete(db.scalars(select(Message).order_by(Message.id.desc())).first())
            db.commit()
    append = conversations.append_user_message_once

    def deleted_meanwhile(db, conversation, content):
        event.listen(db, 'before_flush', lambda *args: _delete(caller, database), once=True)
        return append(db, conversation, content)

    monkeypatch.setattr(conversations, 'append_user_message_once', deleted_meanwhile)

    response = caller.post(path, json={'bot_id': 'hr-bot', 'message': 'Frage', 'conversation_id': conversation_id})

    assert response.status_code == 404
    assert _is_empty(database)


def test_a_deletion_waits_until_the_answer_is_stored(database, caller, monkeypatch):  # noqa: F811
    flush_turn = conversations._flush_turn
    flushed, deletions = [], []

    def deleting_meanwhile(db, conversation):
        flush_turn(db, conversation)
        flushed.append(conversation.id)
        if len(flushed) == 2:
            deletions.append(_started(lambda: caller.delete(_delete_url(database, False))))
            database.wait_for_lock_or_end(deletions[0])

    monkeypatch.setattr(conversations, '_flush_turn', deleting_meanwhile)

    response = _chat(caller)

    assert deletions[0].finish().status_code == 204
    assert response.status_code == 200
    assert _is_empty(database)


@pytest.mark.parametrize('commit', [1, 2, 3])
def test_a_deletion_right_after_a_commit_of_the_turn_is_no_server_error(
    database, caller, monkeypatch, commit  # noqa: F811
):
    get_or_create = conversations.get_or_create_conversation
    append = conversations.append_message
    stored = []

    def deleting_after(db, call):
        stored.append(call)
        if len(stored) == commit:
            event.listen(db, 'after_commit', lambda *args: _delete(caller, database), once=True)

    def create(db, **kwargs):
        deleting_after(db, 'conversation')
        return get_or_create(db, **kwargs)

    def append_message(db, conversation, **kwargs):
        deleting_after(db, 'message')
        return append(db, conversation, **kwargs)

    monkeypatch.setattr(conversations, 'get_or_create_conversation', create)
    monkeypatch.setattr(conversations, 'append_message', append_message)

    assert _chat(caller).status_code == (200 if commit == 3 else 404)
    assert _is_empty(database)


def test_a_thread_deleted_while_it_becomes_a_chat_thread_is_not_found(database, caller):  # noqa: F811
    conversation_id = _chat(caller).json()['conversation_id']
    with database.session() as db:
        user = db.scalars(select(User)).one()
        event.listen(db, 'before_flush', lambda *args: _delete(caller, database), once=True)
        with pytest.raises(conversations.ConversationNotFound):
            conversations.get_or_create_conversation(
                db, user=user, conversation_id=uuid.UUID(conversation_id), bot_id='hr-bot', chat_channel=True
            )


@pytest.fixture
def unanswered(monkeypatch):
    trace = {**TRACE, 'guard': {'triggered': True, 'reason': 'no_context'}, 'retrieval': {'rewritten_query': 'Geheim'}}
    events = [{'type': 'trace', 'trace': trace}, *STREAM_EVENTS[1:]]
    monkeypatch.setattr(settings, 'quality_signals_enabled', True)
    monkeypatch.setattr(runtime_client, 'chat', lambda **kwargs: {**ANSWER, 'trace': trace})
    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: iter(events))


def _live_signals(database) -> list[str]:  # noqa: F811
    with database.session() as db:
        rows = db.scalars(select(QualitySignalOutbox)).all()
        return [row.signal_key for row in rows if not row.payload.get('retracted') or 'Geheim' in str(row.payload)]


def _is_answered(caller, stream) -> bool:  # noqa: F811
    if stream:
        return 'done' in [item['type'] for item in _stream(caller)[1]]
    return _chat(caller).status_code == 200


@pytest.mark.parametrize('stream', [False, True])
def test_no_signal_is_queued_for_a_deleted_question(database, caller, monkeypatch, unanswered, stream):  # noqa: F811
    enqueue = quality_signals.enqueue_unanswered_signal

    def deleted_first(db, **kwargs):
        _delete(caller, database)
        return enqueue(db, **kwargs)

    monkeypatch.setattr(quality_signals, 'enqueue_unanswered_signal', deleted_first)

    assert _is_answered(caller, stream)
    assert _is_empty(database)
    assert _live_signals(database) == []


@pytest.mark.parametrize('stream', [False, True])
def test_a_deletion_holding_the_signal_does_not_break_the_answer(
    database, caller, monkeypatch, unanswered, stream  # noqa: F811
):
    enqueue = quality_signals.enqueue_unanswered_signal
    retract = quality_signals.retract_conversation_signals
    retracted, answering, deletions = threading.Event(), [], []

    def retract_then_wait(db, conversation_ids):
        count = retract(db, conversation_ids)
        retracted.set()
        database.wait_for_lock_or_end(answering[0])
        return count

    def deleting_meanwhile(db, **kwargs):
        deletions.append(_started(lambda: caller.delete(_delete_url(database, False))))
        assert retracted.wait(30)
        return enqueue(db, **kwargs)

    monkeypatch.setattr(quality_signals, 'retract_conversation_signals', retract_then_wait)
    monkeypatch.setattr(quality_signals, 'enqueue_unanswered_signal', deleting_meanwhile)
    ready = threading.Event()

    def answer():
        assert ready.wait(30)
        return _is_answered(caller, stream)

    answering.append(_started(answer))
    ready.set()

    assert answering[0].finish()
    assert deletions[0].finish().status_code == 204
    assert _is_empty(database)
    assert _live_signals(database) == []


def test_a_deletion_waits_for_an_uncommitted_signal(database, caller, monkeypatch, unanswered):  # noqa: F811
    enqueue = quality_signals.enqueue_unanswered_signal
    deletions = []

    def deleting_afterwards(db, **kwargs):
        queued = enqueue(db, **kwargs)
        deletions.append(_started(lambda: caller.delete(_delete_url(database, False))))
        database.wait_for_lock_or_end(deletions[0])
        return queued

    monkeypatch.setattr(quality_signals, 'enqueue_unanswered_signal', deleting_afterwards)

    assert _is_answered(caller, False)
    assert deletions[0].finish().status_code == 204
    assert _is_empty(database)
    assert _live_signals(database) == []


def test_a_failing_signal_does_not_break_the_answer(database, caller, monkeypatch, unanswered):  # noqa: F811
    def failing(db, signal_key, payload):
        db.add(QualitySignalOutbox(signal_key=None, payload=payload))
        db.flush()

    monkeypatch.setattr(quality_signals, '_enqueue', failing)

    assert _is_answered(caller, False)
