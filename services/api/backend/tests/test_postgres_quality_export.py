import json
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from app.core import db as db_module
from app.core.config import settings
from app.core.db import get_db
from app.main import app
from app.models.models import Conversation, Message, MessageFeedback, MessageRole, QualityEventOutbox
from app.services import answer_events, quality_event_relay, quality_signals, runtime_client
from tests.conftest import auth_headers, make_user_with_token
from tests.test_quality_export import SOURCES, TRACE, export, pulse  # noqa: F401

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures('export')]

BACKEND_DIR = Path(__file__).resolve().parent.parent
ANSWER = {'answer': 'Antwort', 'sources': SOURCES, 'trace': TRACE}


class _Database:
    def __init__(self, url: str) -> None:
        self.engine = create_engine(url, future=True, pool_size=10)
        self.session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def get_db(self):
        with self.session() as db:
            yield db

    def wait_for_lock_or_end(self, thread: threading.Thread) -> None:
        deadline = time.monotonic() + 10
        with self.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
            while thread.is_alive():
                waiting = connection.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                ).scalar()
                if waiting:
                    return
                assert time.monotonic() < deadline
                time.sleep(0.01)

    def events(self) -> list[tuple[str, str]]:
        with self.session() as db:
            rows = db.scalars(select(QualityEventOutbox).order_by(QualityEventOutbox.created_at))
            return [(row.event_name, str(row.answer_id)) for row in rows]


@pytest.fixture
def database(postgres_url, monkeypatch):
    config = Config()
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(config, 'head')
    target = _Database(postgres_url)
    monkeypatch.setitem(app.dependency_overrides, get_db, target.get_db)
    monkeypatch.setattr(runtime_client, 'conversation_title', lambda **kwargs: 'Titel')
    monkeypatch.setattr(runtime_client, 'chat', lambda **kwargs: ANSWER)
    monkeypatch.setattr(quality_signals, 'flush_outbox_in_background', lambda: None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db_module, 'SessionLocal', target.session)
        yield target
    target.engine.dispose()


@pytest.fixture
def caller(database):
    with database.session() as db:
        _, token = make_user_with_token(db, username='pg-quality-user')
    return TestClient(app, headers=auth_headers(token), raise_server_exceptions=False)


def _chat(caller, conversation_id=None):
    body = {'bot_id': 'hr-bot', 'message': 'Frage'}
    if conversation_id is not None:
        body['conversation_id'] = conversation_id
    return caller.post('/v1/chat', json=body)


class _Request(threading.Thread):
    def __init__(self, send) -> None:
        super().__init__(daemon=True)
        self.send = send
        self.response = None

    def run(self) -> None:
        self.response = self.send()

    def finish(self):
        self.join(timeout=30)
        assert not self.is_alive()
        return self.response


def _started(send) -> _Request:
    request = _Request(send)
    request.start()
    return request


def _only_conversation(database) -> str:
    with database.session() as db:
        return str(db.scalars(select(Conversation.id)).one())


def _delete_url(database, bulk: bool) -> str:
    return '/v1/conversations' if bulk else f'/v1/conversations/{_only_conversation(database)}'


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('bulk', [False, True])
def test_an_answer_deleted_before_its_event_is_queued_is_not_exported(database, caller, monkeypatch, bulk, stream):
    first = _chat(caller).json()
    record = answer_events.record_answer_completed
    stream_events = [
        {'type': 'trace', 'trace': TRACE},
        {'type': 'delta', 'text': 'Antwort'},
        {'type': 'sources', 'sources': SOURCES},
        {'type': 'done'},
    ]
    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: iter(stream_events))

    def delete_first(db, **kwargs):
        assert _started(lambda: caller.delete(_delete_url(database, bulk))).finish().status_code == 204
        return record(db, **kwargs)

    monkeypatch.setattr(answer_events, 'record_answer_completed', delete_first)
    body = {'bot_id': 'hr-bot', 'message': 'Frage', 'conversation_id': first['conversation_id']}

    response = caller.post('/v1/chat/stream' if stream else '/v1/chat', json=body)

    assert response.status_code == 200
    if stream:
        received = [json.loads(line.removeprefix('data: ')) for line in response.text.splitlines() if line]
        assert [event['type'] for event in received] == ['trace', 'delta', 'sources', 'done']
        answer = received[-1]
    else:
        answer = response.json()
        assert answer['answer'] == 'Antwort'
    assert answer['message_id'] and answer['answer_id'] != first['answer_id']
    assert database.events() == [('weave.data.erasure_requested', first['answer_id'])]


@pytest.mark.parametrize('bulk', [False, True])
def test_a_deletion_overlapping_the_event_transaction_requests_the_erasure(database, caller, monkeypatch, bulk):
    mark_exported = answer_events._mark_exported
    deletions, answer_ids = [], []

    def overlapping(db, answer_id):
        answer_ids.append(str(answer_id))
        mark_exported(db, answer_id)
        deletions.append(_started(lambda: caller.delete(_delete_url(database, bulk))))
        database.wait_for_lock_or_end(deletions[0])

    monkeypatch.setattr(answer_events, '_mark_exported', overlapping)

    _chat(caller)

    assert deletions[0].finish().status_code == 204
    assert database.events() == [('weave.data.erasure_requested', answer_ids[0])]


@pytest.mark.parametrize('bulk', [False, True])
def test_an_answer_finishing_during_the_deletion_is_not_exported(database, caller, monkeypatch, bulk):
    first = _chat(caller).json()
    generating, release = threading.Event(), threading.Event()

    def chat(**kwargs):
        generating.set()
        assert release.wait(30)
        return ANSWER

    monkeypatch.setattr(runtime_client, 'chat', chat)
    answering = _started(lambda: _chat(caller, first['conversation_id']))
    assert generating.wait(30)
    enqueue_erasures = answer_events.enqueue_erasures

    def answer_meanwhile(db, conversation_ids):
        queued = enqueue_erasures(db, conversation_ids)
        release.set()
        database.wait_for_lock_or_end(answering)
        return queued

    monkeypatch.setattr(answer_events, 'enqueue_erasures', answer_meanwhile)

    assert caller.delete(_delete_url(database, bulk)).status_code == 204

    answering.finish()
    events = database.events()
    assert events[0] == ('weave.data.erasure_requested', first['answer_id'])
    assert [name for name, _answer_id in events[1:]] == ['weave.answer.failed']


@pytest.mark.parametrize('with_answer_id', [True, False])
def test_a_rating_and_a_deletion_do_not_deadlock(database, caller, monkeypatch, with_answer_id):
    answer = _chat(caller).json()
    if not with_answer_id:
        with database.session() as db:
            db.get(Message, answer['message_id']).answer_id = None
            db.commit()
    url = f"/v1/messages/{answer['message_id']}/feedback"
    assert caller.put(url, json={'rating': 'helpful'}).status_code == 200
    enqueue_feedback_signal = quality_signals.enqueue_feedback_signal
    deletions = []

    def deleting_meanwhile(db, **kwargs):
        deletions.append(_started(lambda: caller.delete(_delete_url(database, False))))
        database.wait_for_lock_or_end(deletions[0])
        return enqueue_feedback_signal(db, **kwargs)

    monkeypatch.setattr(quality_signals, 'enqueue_feedback_signal', deleting_meanwhile)

    assert caller.put(url, json={'rating': 'wrong'}).status_code == 200

    assert deletions[0].finish().status_code == 204
    with database.session() as db:
        assert db.scalar(select(func.count()).select_from(Message)) == 0


@pytest.mark.parametrize('withdrawn', [False, True])
def test_the_highest_feedback_revision_carries_the_stored_rating(database, caller, monkeypatch, withdrawn):
    answer = _chat(caller).json()
    url = f"/v1/messages/{answer['message_id']}/feedback"
    if not withdrawn:
        assert caller.put(url, json={'rating': 'wrong'}).status_code == 200
    enqueue_feedback_event = answer_events.enqueue_feedback_event
    requests = []

    def overlapping(db, **kwargs):
        queued = enqueue_feedback_event(db, **kwargs)
        if not requests:
            repeat = (lambda: caller.delete(url)) if withdrawn else (lambda: caller.put(url, json={'rating': 'wrong'}))
            requests.append(_started(repeat))
            database.wait_for_lock_or_end(requests[0])
        return queued

    monkeypatch.setattr(answer_events, 'enqueue_feedback_event', overlapping)

    assert caller.put(url, json={'rating': 'helpful'}).status_code == 200

    assert requests[0].finish().status_code in (200, 204)
    with database.session() as db:
        stored = db.scalar(select(MessageFeedback.rating))
        latest = max(
            (row.payload['data'] for row in db.scalars(select(QualityEventOutbox)) if 'revision' in row.payload['data']),
            key=lambda data: data['revision'],
        )
    assert (stored, latest.get('rating')) == ((None, None) if withdrawn else ('wrong', 'wrong'))


def test_concurrent_first_ratings_are_all_stored_in_order(database, caller):
    answer = _chat(caller).json()
    url = f"/v1/messages/{answer['message_id']}/feedback"
    ratings = ['helpful', 'wrong', 'outdated', 'helpful', 'wrong', 'outdated']
    requests = [_started(lambda rating=rating: caller.put(url, json={'rating': rating})) for rating in ratings]

    assert [request.finish().status_code for request in requests] == [200] * len(ratings)

    with database.session() as db:
        stored = db.scalars(select(MessageFeedback)).one().rating
        data = [
            row.payload['data']
            for row in db.scalars(select(QualityEventOutbox))
            if row.event_name == answer_events.FEEDBACK_UPSERTED
        ]
    assert sorted(item['revision'] for item in data) == list(range(1, len(ratings) + 1))
    assert max(data, key=lambda item: item['revision'])['rating'] == stored


def test_a_conversation_deleted_mid_stream_queues_one_failed_event(database, caller, monkeypatch):
    def events():
        yield {'type': 'delta', 'text': 'Ant'}
        assert _started(lambda: caller.delete(_delete_url(database, False))).finish().status_code == 204
        yield {'type': 'trace', 'trace': TRACE}
        yield {'type': 'sources', 'sources': SOURCES}
        yield {'type': 'done'}

    monkeypatch.setattr(runtime_client, 'chat_stream', lambda **kwargs: events())

    response = caller.post('/v1/chat/stream', json={'bot_id': 'hr-bot', 'message': 'Frage'})

    assert '"type": "done"' not in response.text
    with database.session() as db:
        [event] = db.scalars(select(QualityEventOutbox)).all()
    assert event.event_name == 'weave.answer.failed'
    assert (event.payload['data']['error_code'], event.payload['data']['stage']) == ('internal', 'persistence')
    assert event.payload['data']['bot_id'] == 'hr-bot'


def _queued(db, answer_id) -> uuid.UUID:
    return answer_events.enqueue(
        db, event_name=answer_events.FEEDBACK_UPSERTED, answer_id=answer_id, scope=['hr'], data={}
    ).event_id


@pytest.mark.parametrize('status_code', [503, 401])
def test_a_deletion_overlapping_a_deferred_relay_round_does_not_deadlock(
    database, caller, pulse, monkeypatch, status_code
):
    answer_id = uuid.UUID(_chat(caller).json()['answer_id'])
    with database.session() as db:
        db.query(QualityEventOutbox).delete()
        *_, last = sorted(_queued(db, answer_id) for _ in range(4))
        db.get(QualityEventOutbox, last).created_at -= timedelta(minutes=1)
        db.commit()
    pulse.respond(httpx.Response(status_code))
    release = quality_event_relay._release
    deletions, released = [], []

    def deleting_meanwhile(db, event_ids, next_attempt_at):
        deletions.append(_started(lambda: caller.delete(_delete_url(database, False))))
        database.wait_for_lock_or_end(deletions[0])
        released.extend(event_ids)
        release(db, event_ids, next_attempt_at)

    monkeypatch.setattr(quality_event_relay, '_release', deleting_meanwhile)

    with database.session() as db:
        assert quality_event_relay.relay_once(db) == 1

    assert len(released) == 3 and last not in released
    assert deletions[0].finish().status_code == 204
    assert database.events() == [('weave.data.erasure_requested', str(answer_id))]


@pytest.mark.parametrize(
    ('status', 'event_name', 'dropped'),
    [
        ('pending', answer_events.ANSWER_COMPLETED, [1, 1]),
        ('isolated', answer_events.ANSWER_COMPLETED, [0, 0]),
        ('delivered', answer_events.ANSWER_COMPLETED, [0, 0]),
        ('delivered', answer_events.ERASURE_REQUESTED, [0, 0]),
    ],
)
def test_pruning_leaves_rows_locked_by_a_deletion_for_the_next_round(database, status, event_name, dropped):
    current = answer_events.now()
    expired = current - timedelta(days=settings.quality_export_erasure_retention_days, hours=1)
    with database.session() as db:
        for _ in range(2):
            row = answer_events.enqueue(db, event_name=event_name, answer_id=uuid.uuid4(), scope=['hr'], data={})
            row.status, row.created_at = status, expired
            row.delivered_at = expired if status == 'delivered' else None
        db.commit()
        locked = str(row.answer_id)

    with database.session() as deleting, database.session() as db:
        deleting.scalars(
            select(QualityEventOutbox).where(QualityEventOutbox.answer_id == uuid.UUID(locked)).with_for_update()
        ).one()
        assert quality_event_relay.prune(db, current) == dropped[0]
        assert database.events() == [(event_name, locked)]
        deleting.rollback()
        assert quality_event_relay.prune(db, current) == dropped[1]

    assert database.events() == []


def test_the_upgrade_keeps_exported_answers_without_an_export_identity(postgres_url):
    config = Config()
    config.set_main_option('script_location', str(BACKEND_DIR / 'alembic'))
    command.upgrade(config, '0014_benchmark_markers')
    engine = create_engine(postgres_url, future=True)
    user_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (id, username, disabled, is_admin, created_at, kind) "
                    "VALUES (:id, 'alice', false, false, now(), 'user')"
                ),
                {'id': user_id},
            )
            connection.execute(
                text(
                    "INSERT INTO conversations (id, user_id, bot_id, created_at, updated_at, chat_channel) "
                    "VALUES (:id, :user_id, 'hr-bot', now(), now(), true)"
                ),
                {'id': conversation_id, 'user_id': user_id},
            )
            connection.execute(
                text(
                    "INSERT INTO messages (conversation_id, role, content, created_at, quality_exported_at) "
                    "VALUES (:id, 'ASSISTANT', 'Alt', now(), now())"
                ),
                {'id': conversation_id},
            )
            file_node = connection.execute(text("SELECT pg_relation_filenode('messages')")).scalar()

        command.upgrade(config, '0015_quality_export_identity')

        with engine.connect() as connection:
            assert connection.execute(text("SELECT pg_relation_filenode('messages')")).scalar() == file_node
            assert connection.execute(
                text(
                    'SELECT quality_exported_at IS NOT NULL, quality_export_tenant_id, quality_export_installation_id '
                    'FROM messages'
                )
            ).all() == [(True, None, None)]
    finally:
        engine.dispose()
