"""Search statistics and hit feedback (docs/adr/0013-such-statistik.md):
what is recorded of a search, what a report shows to whom, how it is deleted."""

import asyncio
import json
import logging
import threading
import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, inspect, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import Base, SessionLocal, engine
from app.main import app
from app.models.models import SearchEvent, SearchEventHit, SearchEventSpace, SearchSpacePerson, User
from app.schemas.search import SearchHit, SearchScores, SearchSource
from app.services import ingest_identity, retrieval_client, search_statistics, technical_identity
from app.services.search_statistics import MIN_PERSONS, RETENTION_DAYS, SearchRecord, first_day
from app.services.technical_identity import TechnicalGrant
from tests.conftest import auth_headers, client, make_user_with_token

URL = '/v1/search/statistics'
QUESTION = 'Aussteuerungsgründe für Kundennummer 4711?'
_TABLES = (SearchEvent, SearchEventSpace, SearchEventHit, SearchSpacePerson)


class _Retrieval:
    """Weave-Retrieval: `answer` to a search, `documents` it has indexed."""

    def __init__(self) -> None:
        self.answer: httpx.Response | Exception | dict = {'results': []}
        self.documents: dict | httpx.Response = {'documents': [], 'complete': True}
        self.calls: list[tuple[str, dict | None]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if request.url.path == '/api/v1/collections':
            return httpx.Response(200, json=[{'slug': slug} for slug in ('hr', 'it')])
        answer = self.documents if request.url.path == '/api/v1/documents/indexed' else self.answer
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            status, content = answer.status_code, answer.content
        else:
            status, content = 200, json.dumps(answer).encode()
        # Not read yet: with a `timeout_ms` the gateway reads the body itself.
        return httpx.Response(status, stream=httpx.ByteStream(content))


@pytest.fixture(autouse=True)
def retrieval(monkeypatch):
    fake = _Retrieval()
    monkeypatch.setattr(
        retrieval_client, '_client',
        lambda: httpx.Client(base_url='http://retrieval.test', transport=httpx.MockTransport(fake.handle)),
    )
    return fake


class _Ingest:
    """Weave-Ingest: who owns which spaces."""

    def __init__(self) -> None:
        self.owned: dict[str, list[str]] = {}
        self.override = None
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.override is not None:
            return self.override(request)
        user_id = request.url.path.rpartition('/')[2]
        return httpx.Response(200, json={'collections': self.owned.get(user_id, [])})


@pytest.fixture(autouse=True)
def ingest(monkeypatch):
    fake = _Ingest()
    monkeypatch.setattr(settings, 'ingest_api_url', 'http://ingest.test')
    monkeypatch.setattr(settings, 'ingest_service_token', 'api-ingest-token')
    monkeypatch.setattr(ingest_identity, '_client', lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
    # The refresh of each request has its own tests; these people stay as made.
    monkeypatch.setattr('app.core.auth._refresh_ingest_identity', lambda db, user: user)
    return fake


@pytest.fixture
def grant(monkeypatch):
    """Makes a technical identity and returns its headers."""
    grants: dict[str, TechnicalGrant] = {}

    def make(token: str = 'a', **fields) -> dict[str, str]:
        raw = 'wti_' + token * 43
        grants[raw] = TechnicalGrant(**{
            'identity_id': str(uuid.uuid4()), 'name': 'cognigy', 'scopes': ('search',),
            'allowed_collections': ('hr', 'it'), 'allowed_bots': (), **fields,
        })
        return auth_headers(raw)

    monkeypatch.setattr('app.core.auth.resolve_technical_identity', lambda token, charge: grants[token])
    return make


def _person(name: str, **fields) -> dict[str, str]:
    with SessionLocal() as db:
        return auth_headers(make_user_with_token(db, username=name, **fields)[1])


def _owner(ingest, *spaces: str) -> dict[str, str]:
    subject = str(uuid.uuid4())
    ingest.owned[subject] = list(spaces)
    return _person(f'owner-{subject}', oidc_subject=f'weave-ingest:{subject}')


@pytest.fixture
def admin():
    return _person('admin', is_admin=True)


def _hit(collection: str = 'hr', lineage: str = 'doc', rank: int = 1, rerank: float | None = None, rrf: float | None = 0.02):
    return SearchHit(
        rank=rank, text='Geheimer Text', scores=SearchScores(rerank=rerank, rrf=rrf),
        source=SearchSource(document='x.pdf', document_id=str(uuid.uuid4()), chunk_id=1, collection=collection),
    ), lineage


IDENTITY = uuid.uuid4()


def _record(*, person: uuid.UUID | None = None, identity: uuid.UUID = IDENTITY, days_ago: int = 0, **fields) -> uuid.UUID:
    """One search, stored as after a request: of `person`, else of `identity`."""
    record = SearchRecord(**{
        'event_id': uuid.uuid4(), 'user_id': person or identity, 'identity_id': None if person else identity,
        'identity_name': None if person else 'cognigy', 'question': None, 'spaces': ['hr'], 'status': 'ok', **fields,
    })
    search_statistics._store(record)
    with SessionLocal() as db:
        db.execute(update(SearchEvent).where(SearchEvent.id == record.event_id).values(day=first_day(days_ago + 1)))
        if person is not None and days_ago:
            tags = [search_statistics._tag('space', slug, person.hex) for slug in record.spaces]
            db.execute(update(SearchSpacePerson).where(SearchSpacePerson.person_tag.in_(tags)).values(last_day=first_day(days_ago + 1)))
        db.commit()
    return record.event_id


def _rows(model) -> list[dict]:
    with SessionLocal() as db:
        return [
            {column.key: getattr(row, column.key) for column in inspect(model).columns} for row in db.scalars(select(model))
        ]


def _report(headers, **params) -> dict:
    response = client.get(URL, params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _search(headers, **body) -> httpx.Response:
    return client.post('/v1/search', json={'query': QUESTION, **body}, headers=headers)


# --- what is recorded -------------------------------------------------------------


def test_a_search_of_an_identity_is_recorded_with_its_hits(retrieval, grant):
    headers = grant(log_search_questions=True)
    retrieval.answer = {'results': [
        {'rank': 1, 'text': 't', 'document_id': 'd1', 'chunk_id': 1, 'lineage_id': 'l1', 'collection': 'hr',
         'title': 'Geheimer Titel', 'scores': {'rrf': 0.03, 'rerank': 0.3}},
        {'rank': 2, 'text': 't', 'document_id': 'd2', 'chunk_id': 2, 'collection': 'it', 'scores': {'rrf': 0.012}},
        {'rank': 3, 'text': 't', 'document_id': 'd3', 'chunk_id': 3, 'lineage_id': 'l3', 'collection': 'it'},
    ]}
    response = _search(headers)

    (event,) = _rows(SearchEvent)
    assert event['id'].hex == response.headers['X-Request-Id']
    assert event['duration_ms'] >= 0
    with SessionLocal() as db:
        identity = db.scalar(select(User.id).where(User.kind == 'technical'))
    assert {key: value for key, value in event.items() if key not in ('id', 'duration_ms')} == {
        'day': first_day(1), 'identity_id': identity, 'identity_name': 'cognigy', 'caller_tag': None, 'status': 'ok',
        'degraded': None, 'result_count': 3,
        # It had hits.
        'question': None,
    }
    assert sorted(row['collection'] for row in _rows(SearchEventSpace)) == ['hr', 'it']
    assert [
        (row['rank'], row['collection'], row['lineage_id'], row['score_basis'], row['score_bucket'], row['rating'])
        for row in sorted(_rows(SearchEventHit), key=lambda row: row['rank'])
    ] == [(1, 'hr', 'l1', 'rerank', 3, None), (2, 'it', 'd2', 'rrf', 2, None), (3, 'it', 'l3', None, None, None)]
    assert _rows(SearchSpacePerson) == []


def test_nothing_recorded_says_which_person_searched(retrieval):
    people = [_person(name, team='Vertrieb', oidc_subject=f'weave-ingest:{name}') for name in ('alice', 'bob')]
    for headers in (*people, people[0]):
        assert _search(headers).status_code == 200

    stored = repr([_rows(model) for model in _TABLES])
    with SessionLocal() as db:
        for user in db.scalars(select(User)):
            for told in (user.username, user.id.hex, str(user.id), 'Vertrieb'):
                assert told not in stored
    # Not the number: the random ids can contain it.
    assert 'ussteuer' not in stored and 'undennummer' not in stored
    events = _rows(SearchEvent)
    assert [(row['identity_id'], row['identity_name'], row['question']) for row in events] == [(None, None, None)] * 3
    # Nor do they join: not the searches of one person, not the person across spaces.
    tags = [row['caller_tag'] for row in events] + [row['person_tag'] for row in _rows(SearchSpacePerson)]
    assert len(tags) == len(set(tags)) == 3 + 2 * 2


@pytest.mark.parametrize(('allowed', 'answer', 'stored'), [
    (True, {'results': []}, 'aussteuerungsgründe für kundennummer […]'),
    (False, {'results': []}, None),
    (True, {'results': [{'text': 't', 'document_id': 'd', 'chunk_id': 1, 'collection': 'hr'}]}, None),
    # Not a gap in the documents: the search had to do without something.
    (True, {'results': [], 'trace': {'embedding_error': True}}, None),
    (True, httpx.ReadTimeout('late'), None),
    (True, httpx.Response(400, json={'detail': 'no'}), None),
    (True, httpx.Response(500), None),
])
def test_only_allowed_questions_without_hits_are_stored(retrieval, grant, caplog, allowed, answer, stored):
    caplog.set_level(logging.DEBUG)
    retrieval.answer = answer
    _search(grant(log_search_questions=allowed), timeout_ms=1000)
    (event,) = _rows(SearchEvent)
    assert event['question'] == stored
    assert 'ussteuer' not in caplog.text and 'undennummer' not in caplog.text


@pytest.mark.parametrize(('answer', 'body', 'code', 'status', 'degraded', 'spaces'), [
    ({'results': []}, {'collection': 'hr'}, 200, 'ok', None, ['hr']),
    ({'results': []}, {'collection': 'geheim'}, 200, 'no_space', None, ['']),
    ({'results': [], 'trace': {'rerank_error': True}}, {}, 200, 'ok', 'rerank_error', ['hr', 'it']),
    (httpx.ReadTimeout('late'), {'timeout_ms': 1000}, 200, 'ok', 'timeout', ['hr', 'it']),
    (httpx.Response(400, json={'detail': 'no'}), {}, 422, 'rejected', None, ['hr', 'it']),
    (httpx.ConnectError('down'), {}, 502, 'error', None, ['hr', 'it']),
    # A malformed hit: a crash of this gateway.
    ({'results': [{'chunk_id': 1}]}, {}, 500, 'error', None, ['hr', 'it']),
])
def test_every_outcome_is_recorded(retrieval, grant, answer, body, code, status, degraded, spaces):
    headers = grant()
    retrieval.answer = answer
    response = TestClient(app, raise_server_exceptions=False).post('/v1/search', json={'query': 'x', **body}, headers=headers)
    assert response.status_code == code
    (event,) = _rows(SearchEvent)
    assert (event['id'].hex, event['status'], event['degraded'], event['result_count']) == (
        response.headers['X-Request-Id'], status, degraded, 0
    )
    assert sorted(row['collection'] for row in _rows(SearchEventSpace)) == spaces


def test_what_never_becomes_a_search_is_not_recorded(grant):
    assert client.post('/v1/search', json={'query': 'x'}).status_code == 401
    assert _search(grant(scopes=('chat',))).status_code == 403
    assert _search(grant(), top_k=0).status_code == 422
    assert [_rows(model) for model in _TABLES] == [[]] * 4


def test_a_search_does_not_notice_that_recording_fails(monkeypatch, retrieval, grant, caplog):
    def fail(db, record):
        # What SQLAlchemy's errors look like: statement and values in the text.
        raise OperationalError('INSERT', {'question': record.question}, Exception(record.question))

    monkeypatch.setattr(search_statistics, '_insert', fail)
    response = _search(grant(log_search_questions=True))
    assert (response.status_code, response.json()['results']) == (200, [])
    (line,) = [record.getMessage() for record in caplog.records if record.name == search_statistics.__name__]
    assert line == f"search: request_id={response.headers['X-Request-Id']} not in the statistics: OperationalError"
    assert 'ussteuer' not in caplog.text


def test_recording_starts_after_the_last_byte_also_after_a_crash(monkeypatch):
    order = []
    monkeypatch.setattr(search_statistics, '_store', lambda record: order.append(record))

    async def crashing(scope, receive, send):
        scope['state'] = {search_statistics._STATE_KEY: 'record'}
        await send('start')
        await send('end')
        raise ZeroDivisionError

    async def send(message):
        order.append(message)

    with pytest.raises(ZeroDivisionError):
        asyncio.run(search_statistics.SearchStatisticsMiddleware(crashing)({'type': 'http'}, None, send))
    assert order == ['start', 'end', 'record']
    # Outermost: RequestIdMiddleware has answered the crash by then.
    assert app.user_middleware[0].cls is search_statistics.SearchStatisticsMiddleware


# --- the figures --------------------------------------------------------------------


def test_figures_of_a_space_and_an_identity(admin):
    other = uuid.uuid4()
    for duration in range(1, 21):
        _record(duration_ms=duration * 10, hits=[_hit(lineage='a')])
    _record(duration_ms=1000, spaces=['hr', 'it'], question='Wo?')
    _record(duration_ms=1000, degraded='timeout')
    _record(duration_ms=9999, status='error')
    _record(duration_ms=9999, status='rejected')
    _record(duration_ms=5, identity=other, identity_name='n8n', spaces=['it'], question='wo')
    _record(duration_ms=5, identity=other, identity_name='n8n', spaces=[], status='no_space')

    report = _report(admin)
    hr = {
        'searches': 24, 'errors': 1, 'rejected': 1, 'error_rate': 0.0417, 'degraded': 1, 'without_hits': 1,
        'without_hits_rate': 0.0476, 'median_ms': 110, 'p95_ms': 1000, 'useful': 0, 'not_useful': 0,
    }
    it = {
        'searches': 2, 'errors': 0, 'rejected': 0, 'error_rate': 0.0, 'degraded': 0, 'without_hits': 2,
        'without_hits_rate': 1.0, 'median_ms': 5, 'p95_ms': 1000, 'useful': 0, 'not_useful': 0,
    }
    nowhere = {**it, 'searches': 1, 'without_hits': 0, 'without_hits_rate': None, 'median_ms': None, 'p95_ms': None}
    assert report['spaces'] == [{'collection': None, **nowhere}, {'collection': 'hr', **hr}, {'collection': 'it', **it}]
    # The search over both spaces counts once.
    assert (report['total']['searches'], report['total']['without_hits']) == (26, 2)
    assert [(row['identity_id'], row['name'], row['searches']) for row in report['identities']] == [
        (str(IDENTITY), 'cognigy', 24), (str(other), 'n8n', 2),
    ]
    assert {**report['identities'][0], 'identity_id': None, 'name': None} == {'identity_id': None, 'name': None, **hr}
    assert report['people'] is None
    assert report['questions_without_hits'] == [{'question': 'wo', 'searches': 2}]
    assert (report['first_day'], report['last_day']) == (str(first_day(30)), str(first_day(1)))

    assert _report(admin, identity_id=str(other))['total']['searches'] == 2
    only_it = _report(admin, collection='it')
    assert only_it['total'] == it
    assert [row['collection'] for row in only_it['spaces']] == ['it']


def test_an_empty_report(admin):
    report = _report(admin)
    assert report['total'] == {
        'searches': 0, 'errors': 0, 'rejected': 0, 'error_rate': None, 'degraded': 0, 'without_hits': 0,
        'without_hits_rate': None, 'median_ms': None, 'p95_ms': None, 'useful': 0, 'not_useful': 0,
    }
    assert [report[key] for key in (
        'spaces', 'identities', 'people', 'questions_without_hits', 'found_documents', 'unfound_documents', 'scores',
    )] == [[], [], None, [], [], None, []]


def test_the_latest_name_of_an_identity_is_shown(admin):
    _record(identity_name='Z alt', days_ago=3)
    _record(identity_name='A neu')
    assert [(row['name'], row['searches']) for row in _report(admin)['identities']] == [('A neu', 2)]


def test_scores_per_day_and_basis(admin):
    _record(days_ago=1, hits=[_hit(rerank=0.3), _hit(rerank=0.299, rank=2), _hit(rerank=1.0, rank=3), _hit(rerank=-2.0, rank=4)])
    _record(hits=[_hit(rrf=0.0328), _hit(rrf=0.015, rank=2), _hit(rrf=9.0, rank=3), _hit(rrf=None, rank=4)])
    _record(hits=[_hit(rerank=0.31)])
    today, yesterday = str(first_day(1)), str(first_day(2))
    assert _report(admin)['scores'] == [
        {'day': yesterday, 'score_basis': 'rerank', 'bucket_size': 0.1, 'counts': [1, 0, 1, 1, 0, 0, 0, 0, 0, 1]},
        {'day': today, 'score_basis': 'rerank', 'bucket_size': 0.1, 'counts': [0, 0, 0, 1, 0, 0, 0, 0, 0, 0]},
        {'day': today, 'score_basis': 'rrf', 'bucket_size': 0.005, 'counts': [0, 0, 0, 1, 0, 0, 1, 0, 0, 1]},
    ]


def _documents(*names: str, collection: str = 'hr') -> list[dict]:
    return [
        {'document_id': f'id-{name}', 'lineage_id': name, 'collection': collection, 'title': f'Titel {name}',
         'indexed_at': '2026-01-01T00:00:00Z'} for name in names
    ]


def test_found_and_unfound_documents(admin, retrieval):
    # Three hits of one document are one search that found it.
    _record(hits=[_hit(lineage='a'), _hit(lineage='a', rank=2), _hit(lineage='b', rank=3)])
    _record(hits=[_hit(lineage='a'), _hit(lineage='gone', rank=2)])
    _record(spaces=['it'], hits=[_hit('it', lineage='c')])
    retrieval.documents = {'documents': _documents('a', 'b', 'c', 'd'), 'complete': True}

    report = _report(admin, collection='hr')
    assert [(row['lineage_id'], row['document_id'], row['title'], row['searches']) for row in report['found_documents']] == [
        ('a', 'id-a', 'Titel a', 2), ('b', 'id-b', 'Titel b', 1), ('gone', None, None, 1),
    ]
    assert report['unfound_documents']['count'] == 2
    assert [row['title'] for row in report['unfound_documents']['documents']] == ['Titel c', 'Titel d']
    assert retrieval.calls == [('/api/v1/documents/indexed', {'slugs': ['hr'], 'lineage_ids': None})]

    retrieval.documents = {'documents': _documents('a', 'd'), 'complete': False}
    assert _report(admin, collection='hr')['unfound_documents']['count'] is None

    # Without a space only the titles are asked for, and a title of another space is not taken.
    retrieval.calls.clear()
    retrieval.documents = {'documents': _documents('a', 'c'), 'complete': True}
    report = _report(admin)
    assert {row['lineage_id']: row['title'] for row in report['found_documents']} == {
        'a': 'Titel a', 'b': None, 'c': None, 'gone': None,
    }
    assert report['unfound_documents'] is None
    assert retrieval.calls == [
        ('/api/v1/documents/indexed', {'slugs': ['hr', 'it'], 'lineage_ids': ['a', 'b', 'c', 'gone']}),
    ]


@pytest.mark.parametrize('answer', [
    httpx.Response(404), httpx.ConnectError('down'), {'documents': None}, {'documents': [{}], 'complete': True}, [],
])
def test_without_retrieval_the_figures_are_still_there(admin, retrieval, answer):
    _record(hits=[_hit(lineage='a')])
    retrieval.documents = answer
    report = _report(admin, collection='hr')
    assert (report['total']['searches'], report['found_documents'][0]['title']) == (1, None)
    # Not known is not the same as none.
    assert report['unfound_documents'] is None


def test_a_search_stored_while_the_report_is_made_does_no_harm(admin):
    _record(hits=[_hit(lineage='a')])
    stored = []

    def store_one_more(connection, cursor, statement, *_args):
        # Between the first and the second query of each group of figures. On the
        # same connection: SQLite locks out another one, Postgres would not.
        if 'AS median' in statement:
            new = uuid.uuid4()
            stored.append(new)
            search_statistics._insert(Session(bind=connection), SearchRecord(
                event_id=new, user_id=new, identity_id=new, identity_name='neu', question=None, spaces=[str(new)], status='ok',
            ))

    event.listen(engine, 'before_cursor_execute', store_one_more)
    try:
        report = _report(admin)
    finally:
        event.remove(engine, 'before_cursor_execute', store_one_more)
    assert len(stored) == 3 == len(_rows(SearchEvent)) - 1
    assert [row['identity_id'] for row in report['identities']] == [str(IDENTITY)]


# --- people ---------------------------------------------------------------------------


def test_people_are_shown_only_as_a_sum_and_only_when_there_are_enough(admin, ingest):
    people = [uuid.uuid4() for _ in range(MIN_PERSONS)]
    _record(hits=[_hit(lineage='bot')])
    # One person searching a lot is still one person.
    for person in [people[0]] * 20 + people[:-1]:
        _record(person=person, duration_ms=777, hits=[_hit(lineage='privat')])
    event = _record(person=people[0], degraded='timeout')
    owner = _owner(ingest, 'hr')

    for headers in (admin, owner):
        for params in ({}, {'collection': 'hr'}, {'days': 1}):
            report = _report(headers, **params)
            assert report['people'] is None
            assert report['total']['searches'] == 1
            assert 'privat' not in json.dumps(report) and '777' not in json.dumps(report)
            assert event.hex not in json.dumps(report)

    # The fifth one, long ago: from then on all are in the figures of the whole period.
    _record(person=people[-1], days_ago=20, hits=[_hit(lineage='privat')])
    for headers in (admin, owner):
        report = _report(headers)
        assert (report['people']['searches'], report['people']['degraded'], report['total']['searches']) == (26, 1, 27)
        assert {row['lineage_id']: row['searches'] for row in report['found_documents']} == {'bot': 1, 'privat': 25}
        assert [row['identity_id'] for row in report['identities']] == [str(IDENTITY)]
    assert _report(admin, identity_id=str(IDENTITY))['people'] is None


def test_no_figure_is_about_less_than_the_whole_period_of_people(admin, ingest):
    # Enough people this month, but only one of them today.
    people = [uuid.uuid4() for _ in range(MIN_PERSONS)]
    for person in people:
        _record(person=person, days_ago=10, hits=[_hit(lineage='alt', rerank=0.5)])
    for _ in range(3):
        _record(person=people[0], duration_ms=777, hits=[_hit(lineage='privat', rerank=0.95)])
    _record(hits=[_hit(lineage='bot', rerank=0.15)])
    for headers in (admin, _owner(ingest, 'hr')):
        for days in (1, RETENTION_DAYS - 1):
            report = _report(headers, collection='hr', days=days)
            assert (report['people'], report['total']['searches']) == (None, 1)
            assert 'privat' not in json.dumps(report) and '777' not in json.dumps(report)
        report = _report(headers)
        assert (report['people']['searches'], report['total']['searches']) == (MIN_PERSONS + 3, MIN_PERSONS + 4)
        # Per day, so never of people.
        assert [(row['day'], row['counts']) for row in report['scores']] == [
            (str(first_day(1)), [0, 1, 0, 0, 0, 0, 0, 0, 0, 0]),
        ]


def test_enough_people_in_one_space_do_not_open_another(admin):
    people = [uuid.uuid4() for _ in range(MIN_PERSONS)]
    for person in people:
        _record(person=person, spaces=['hr'])
    _record(person=people[0], spaces=['hr', 'it'], hits=[_hit('it', lineage='privat')])
    report = _report(admin)
    assert [(row['collection'], row['searches']) for row in report['spaces']] == [('hr', MIN_PERSONS + 1)]
    assert report['found_documents'] == []
    assert _report(admin, collection='it')['total']['searches'] == 0


# --- who may see what -------------------------------------------------------------------


def test_an_owner_sees_only_their_own_spaces_also_of_shared_searches(ingest, retrieval):
    _record(spaces=['hr', 'geheim'], hits=[_hit('geheim', lineage='fremd', rerank=0.95), _hit('hr', lineage='eigen', rank=2, rerank=0.15)])
    _record(spaces=['geheim'], question='Fremde Frage', identity=uuid.uuid4(), identity_name='fremder-bot')
    _record(spaces=['hr', 'geheim'], question='Gemeinsame Frage')
    with SessionLocal() as db:
        db.execute(update(SearchEventHit).values(rating='useful'))
        db.commit()
    retrieval.documents = {'documents': _documents('eigen') + _documents('fremd', collection='geheim'), 'complete': True}
    owner = _owner(ingest, 'hr', 'leer')

    for params in ({}, {'collection': 'hr'}):
        report = _report(owner, **params)
        text = json.dumps(report, ensure_ascii=False).lower()
        assert 'geheim' not in text and 'fremd' not in text
        assert [(row['collection'], row['searches'], row['useful']) for row in report['spaces']] == [('hr', 2, 1)]
        assert (report['total']['searches'], report['total']['useful']) == (2, 1)
        assert [row['title'] for row in report['found_documents']] == ['Titel eigen']
        assert [row['counts'] for row in report['scores']] == [[0, 1, 0, 0, 0, 0, 0, 0, 0, 0]]
        assert [row['question'] for row in report['questions_without_hits']] == ['gemeinsame frage']
    assert all('geheim' not in (body or {}).get('slugs', []) for _, body in retrieval.calls)
    assert _report(owner, collection='leer')['total']['searches'] == 0

    # The same answer for a space that exists and one that does not.
    answers = [client.get(URL, params={'collection': slug}, headers=owner) for slug in ('geheim', 'gibt-es-nicht')]
    assert {(answer.status_code, answer.text) for answer in answers} == {(404, '{"detail":"Collection not found"}')}


def test_the_owner_is_asked_for_by_ingest_id_with_the_service_token(ingest):
    _report(_owner(ingest, 'hr'))
    (request,) = ingest.requests
    (subject,) = ingest.owned
    assert str(request.url) == f'http://ingest.test/api/v1/internal/owned-collections/{subject}'
    assert request.headers['Authorization'] == 'Bearer api-ingest-token'


@pytest.mark.parametrize('answer', [
    # An older Weave-Ingest without the route, a wrong token, an outage, nonsense.
    httpx.Response(404, json={'detail': 'Not Found'}), httpx.Response(401), httpx.Response(500), httpx.Response(200, text='x'),
    httpx.Response(200, json={}), httpx.Response(200, json=[]), httpx.Response(200, json={'collections': None}),
    httpx.Response(200, json={'collections': 'hr'}), httpx.Response(200, json={'collections': ['hr', None]}),
    httpx.Response(200, json={'collections': ['']}), httpx.ConnectError('down'),
])
def test_without_an_answer_about_owners_there_is_no_access(ingest, answer):
    _record()

    def respond(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    ingest.override = respond
    owner = _owner(ingest, 'hr')
    for params in ({}, {'collection': 'hr'}):
        response = client.get(URL, params=params, headers=owner)
        assert (response.status_code, response.json()) == (503, {'detail': 'Access authority unavailable'})


def test_without_the_service_token_there_is_no_access(ingest, monkeypatch):
    owner = _owner(ingest, 'hr')
    monkeypatch.setattr(settings, 'ingest_service_token', '')
    assert client.get(URL, headers=owner).status_code == 503
    assert ingest.requests == []


def test_whoever_owns_nothing_sees_nothing(ingest):
    _record(spaces=['hr'])
    _record(spaces=[], status='no_space')
    # No account in Weave-Ingest (created by the CLI or direct OIDC), and one that owns no space.
    strangers = [_person('cli'), _person('oidc', oidc_subject='https://idp|1'), _owner(ingest)]
    # A grant that belongs to nobody must not become theirs.
    ingest.owned['None'] = ingest.owned[''] = ['hr']
    for headers in strangers:
        report = _report(headers)
        assert (report['total']['searches'], report['spaces'], report['identities']) == (0, [], [])
        assert client.get(URL, params={'collection': 'hr'}, headers=headers).status_code == 404
    assert len(ingest.requests) == 2


def test_statistics_need_a_person(grant):
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers=grant()).status_code == 403


@pytest.mark.parametrize('params', [{'days': 0}, {'days': 31}, {'identity_id': 'x'}, {'collection': ''}])
def test_unusable_parameters_are_refused(admin, params):
    assert client.get(URL, params=params, headers=admin).status_code == 422


# --- 30 days ------------------------------------------------------------------------------


def test_expired_rows_are_neither_shown_nor_kept(admin, ingest):
    _record(days_ago=RETENTION_DAYS - 1, question='Noch da', hits=[])
    _record(days_ago=RETENTION_DAYS, question='Abgelaufen')
    expired = _record(days_ago=RETENTION_DAYS, hits=[_hit(lineage='alt')])
    for _ in range(MIN_PERSONS):
        _record(person=uuid.uuid4(), days_ago=RETENTION_DAYS)
    _record(person=uuid.uuid4())

    report = _report(admin)
    assert report['people'] is None
    assert report['total']['searches'] == 1
    assert report['questions_without_hits'] == [{'question': 'noch da', 'searches': 1}]
    assert report['found_documents'] == []
    assert _report(admin, days=RETENTION_DAYS - 1)['total']['searches'] == 0

    with SessionLocal() as db:
        search_statistics.delete_expired(db)
    assert [len(_rows(model)) for model in _TABLES] == [2, 2, 0, 1]
    assert expired not in [row['id'] for row in _rows(SearchEvent)]


def test_the_clean_up_runs_at_the_start_and_then_every_hour_even_after_a_failure(monkeypatch):
    waits, rounds = [], []

    class _Stopped(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return len(waits) == 3

    def delete(db):
        rounds.append(db)
        if len(rounds) == 1:
            raise OperationalError('DELETE', {}, Exception('down'))

    monkeypatch.setattr(search_statistics, 'delete_expired', delete)
    search_statistics._clean_up_until(_Stopped())
    assert (len(rounds), waits) == (3, [3600.0] * 3)


def test_the_service_starts_and_stops_the_clean_up():
    _record(days_ago=RETENTION_DAYS)
    with TestClient(app):
        (thread,) = [t for t in threading.enumerate() if t.name == 'search-statistics-cleanup']
        for _ in range(100):
            if not _rows(SearchEvent):
                break
            thread.join(0.05)
        assert _rows(SearchEvent) == []
    thread.join(5)
    assert not thread.is_alive()


# --- feedback -------------------------------------------------------------------------------


def _rate(request_id: str, headers, *ratings: tuple[int, str]) -> int:
    return client.put(
        f'/v1/search/{request_id}/feedback', headers=headers,
        json={'hits': [{'rank': rank, 'rating': rating} for rank, rating in ratings]},
    ).status_code


def _ratings() -> list[str | None]:
    return [row['rating'] for row in sorted(_rows(SearchEventHit), key=lambda row: row['rank'])]


def test_only_whoever_searched_may_rate_the_hits(retrieval, grant, admin):
    retrieval.answer = {'results': [
        {'rank': rank, 'text': 't', 'document_id': 'd', 'chunk_id': rank, 'collection': 'hr'} for rank in (1, 2)
    ]}
    alice, bob, bot, other_bot = _person('alice'), _person('bob'), grant('a'), grant('b')
    for caller, strangers in ((alice, (bob, bot, admin)), (bot, (other_bot, alice, admin))):
        request_id = _search(caller).headers['X-Request-Id']
        for stranger in strangers:
            assert _rate(request_id, stranger, (1, 'useful')) == 404
        assert _ratings() == [None, None]
        assert _rate(request_id, caller, (1, 'useful'), (2, 'useful')) == 204
        assert _rate(request_id, caller, (2, 'not_useful')) == 204
        assert _ratings() == ['useful', 'not_useful']
        # All or nothing.
        assert _rate(request_id, caller, (1, 'not_useful'), (3, 'useful')) == 404
        assert _ratings() == ['useful', 'not_useful']
        with SessionLocal() as db:
            for model in (SearchEventHit, SearchEventSpace, SearchEvent):
                db.execute(model.__table__.delete())
            db.commit()
        for unknown in (request_id, uuid.uuid4().hex, 'x', '1'):
            assert _rate(unknown, caller, (1, 'useful')) == 404


def test_feedback_is_summed_up(retrieval, grant, admin):
    retrieval.answer = {'results': [
        {'rank': rank, 'text': 't', 'document_id': 'd', 'chunk_id': rank, 'collection': slug}
        for rank, slug in ((1, 'hr'), (2, 'it'), (3, 'hr'))
    ]}
    bot = grant()
    _rate(_search(bot).headers['X-Request-Id'], bot, (1, 'useful'), (2, 'useful'), (3, 'not_useful'))
    _search(bot)
    report = _report(admin)
    sums = [(row['useful'], row['not_useful']) for row in (report['total'], *report['identities'], *report['spaces'])]
    assert sums == [(2, 1), (2, 1), (1, 1), (1, 0)]


def test_an_expired_search_can_no_longer_be_rated(retrieval, grant):
    retrieval.answer = {'results': [{'text': 't', 'document_id': 'd', 'chunk_id': 1, 'collection': 'hr'}]}
    bot = grant()
    request_id = _search(bot).headers['X-Request-Id']
    with SessionLocal() as db:
        db.execute(update(SearchEvent).values(day=first_day(1) - timedelta(days=RETENTION_DAYS)))
        db.commit()
    assert _rate(request_id, bot, (1, 'useful')) == 404


@pytest.mark.parametrize('body', [
    {}, {'hits': []}, {'hits': [{'rank': 1}]}, {'hits': [{'rank': 0, 'rating': 'useful'}]},
    {'hits': [{'rank': 1, 'rating': 'super'}]}, {'hits': [{'rank': 1, 'rating': 'useful', 'comment': 'von Max'}]},
    {'hits': [{'rank': 1, 'rating': 'useful'}], 'comment': 'von Max'},
    {'hits': [{'rank': 1, 'rating': 'useful'}, {'rank': 1, 'rating': 'not_useful'}]},
    {'hits': [{'rank': rank, 'rating': 'useful'} for rank in range(1, 52)]},
])
def test_unusable_feedback_is_refused(grant, body):
    assert client.put(f'/v1/search/{uuid.uuid4().hex}/feedback', json=body, headers=grant()).status_code == 422


# --- the database -----------------------------------------------------------------------------


def test_the_migration_creates_what_the_models_describe(tmp_path, monkeypatch):
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine

    from tests.test_migrations import _alembic_config

    url = f'sqlite:///{tmp_path / "search_statistics.db"}'
    monkeypatch.setattr(settings, 'database_url', url)
    cfg = _alembic_config()
    engine = create_engine(url)
    tables = {model.__tablename__ for model in _TABLES}

    command.upgrade(cfg, 'head')
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    assert [entry for entry in differences if any(table in repr(entry) for table in tables)] == []
    command.downgrade(cfg, '0011_technical_principals')
    assert not tables & set(inspect(engine).get_table_names())
    command.upgrade(cfg, 'head')
    assert tables <= set(inspect(engine).get_table_names())
