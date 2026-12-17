"""Classification, review dates and validity of documents (Weave-Knowledge's
migration 0015) in POST /api/v1/search: the filters `max_classification` and
`valid_at`, the hit fields, and what happens while the columns do not exist yet.
Plus the index state in the trace. Everything through the real route."""

import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.db import Base, get_db
from app.main import app
from app.models.models import Chunk, Collection, Document, DocumentStatus
from app.schemas.search import SearchFilters
from app.services import search as search_service
from app.services.embeddings import FakeEmbeddingProvider
from tests.conftest import (
    AUTH_HEADERS, RUNTIME_HEADERS, TestingSessionLocal, client, make_chunk, make_collection, make_document,
)

_TEXT = 'Beitrag der Tierversicherung'
_NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        for model in (Chunk, Document, Collection):
            session.query(model).delete()
        session.commit()
        session.close()


def _seed(db, name: str, **fields) -> str:
    document = make_document(
        source_job_id=name, status=DocumentStatus.INDEXED, **{'indexed_at': _NOW, 'collection_slug': 'space', **fields}
    )
    db.add(document)
    db.flush()
    db.add(make_chunk(
        document, text=_TEXT, embedding=FakeEmbeddingProvider().embed_query(_TEXT),
        embedding_model=settings.embedding_model,
    ))
    db.commit()
    return name


def _search(**fields) -> dict:
    response = client.post('/api/v1/search', json={'query': _TEXT, 'top_k': 100, 'final_k': 100, **fields},
                           headers=AUTH_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def _hits(**fields) -> dict[str, dict]:
    return {hit['source_job_id']: hit for hit in _search(**fields)['results']}


# --- classification ------------------------------------------------------------------

_SPACES = {
    'offen': ('public', _NOW),
    'intern': ('internal', _NOW),
    'geheim': ('confidential', _NOW),
    'unbekannt': ('weird', _NOW),
    # Older than the mirror may be: its value may have been changed since.
    'veraltet': ('public', _NOW - timedelta(minutes=20)),
    'veraltet-geheim': ('confidential', _NOW - timedelta(minutes=20)),
}
# (space, the document's own value) -> effective classification
_EFFECTIVE = {
    ('offen', None): 'public',
    ('offen', 'internal'): 'internal',
    ('offen', 'confidential'): 'confidential',
    # An unknown value of its own is not "no value": it does not inherit.
    ('offen', 'weird'): 'internal',
    ('intern', None): 'internal',
    ('intern', 'public'): 'public',
    ('geheim', None): 'confidential',
    ('geheim', 'public'): 'public',
    ('unbekannt', None): 'internal',
    ('veraltet', None): 'internal',
    ('veraltet', 'public'): 'public',
    # That must not open what was closed.
    ('veraltet-geheim', None): 'confidential',
    ('veraltet-geheim', 'public'): 'public',
    ('ohne-zeile', None): 'internal',
    ('ohne-zeile', 'confidential'): 'confidential',
    (None, None): 'internal',
    (None, 'public'): 'public',
}


@pytest.fixture
def classified(db):
    for slug, (classification, synced_at) in _SPACES.items():
        db.add(make_collection(slug=slug, classification=classification, synced_at=synced_at))
    return {
        _seed(db, f'{space}/{own}', collection_slug=space, classification=own): effective
        for (space, own), effective in _EFFECTIVE.items()
    }


@pytest.mark.parametrize('mode', ['hybrid', 'semantic', 'lexical'])
@pytest.mark.parametrize('timeout_ms', [None, 5000])
@pytest.mark.parametrize(
    ('highest', 'allowed'),
    [(None, 3), ('confidential', 3), ('internal', 2), ('public', 1)],
)
def test_the_filter_and_the_hits_follow_one_rule(classified, mode, timeout_ms, highest, allowed):
    levels = ['public', 'internal', 'confidential'][:allowed]
    hits = _hits(mode=mode, timeout_ms=timeout_ms, filters={'max_classification': highest})
    assert {name: hit['classification'] for name, hit in hits.items()} == {
        name: effective for name, effective in classified.items() if effective in levels
    }


def test_max_classification_is_applied_before_the_candidates_are_cut(db):
    for number in range(5):
        _seed(db, f'intern-{number}')
    _seed(db, 'offen', classification='public')
    # Every chunk matches equally well, so the others come first.
    assert list(_hits(top_k=1, final_k=1)) == ['intern-0']
    assert list(_hits(top_k=1, final_k=1, filters={'max_classification': 'public'})) == ['offen']


def test_max_classification_never_widens_the_scope(classified):
    hits = _hits(allowed_collections=['intern'], filters={'max_classification': 'confidential'})
    assert set(hits) == {'intern/None', 'intern/public'}


def test_a_document_reclassified_during_the_search_is_dropped(db, monkeypatch):
    _seed(db, 'a', classification='public')
    _seed(db, 'b', classification='public')
    fuse = search_service.rrf_fuse

    def reclassify(*args, **kwargs):
        with TestingSessionLocal() as other:
            other.query(Document).filter(Document.source_job_id == 'a').update({'classification': 'internal'})
            other.commit()
        return fuse(*args, **kwargs)

    monkeypatch.setattr(search_service, 'rrf_fuse', reclassify)
    body = _search(filters={'max_classification': 'public'})
    assert [(hit['source_job_id'], hit['rank']) for hit in body['results']] == [('b', 1)]
    assert body['trace']['returned'] == 1


# --- validity ------------------------------------------------------------------------


def _utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


@pytest.fixture
def periods(db):
    for name, fields in {
        'immer': {},
        'bis-15': {'valid_until': _utc(2026, 12, 15, 23, 59, 59, 999999)},
        'bis-16': {'valid_until': _utc(2026, 12, 16, 23, 59, 59, 999999)},
        'bis-16-frueh': {'valid_until': _utc(2026, 12, 16, 8)},
        'ab-16-mittags': {'valid_from': _utc(2026, 12, 16, 12)},
        'ab-17': {'valid_from': _utc(2026, 12, 17)},
        'alle-tage': {'valid_from': _utc(1, 1, 2), 'valid_until': _utc(9999, 12, 30)},
    }.items():
        _seed(db, name, **fields)


_ALL = {'immer', 'bis-15', 'bis-16', 'bis-16-frueh', 'ab-16-mittags', 'ab-17', 'alle-tage'}


@pytest.mark.parametrize('mode', ['hybrid', 'semantic', 'lexical'])
@pytest.mark.parametrize(
    ('filters', 'missing'),
    [
        (None, set()),
        ({'valid_at': None}, set()),
        ({'valid_at': '2026-12-16'}, {'bis-15', 'ab-17'}),
        ({'valid_at': '2026-12-17'}, {'bis-15', 'bis-16', 'bis-16-frueh'}),
        ({'valid_at': '0001-01-01'}, {'ab-16-mittags', 'ab-17', 'alle-tage'}),
        ({'valid_at': '9999-12-31'}, {'bis-15', 'bis-16', 'bis-16-frueh', 'alle-tage'}),
    ],
)
def test_valid_at_is_a_whole_day(periods, mode, filters, missing):
    assert set(_hits(mode=mode, filters=filters)) == _ALL - missing


# --- hit fields ----------------------------------------------------------------------


def test_a_hit_says_how_current_and_usable_its_document_is(db):
    _seed(
        db, 'faellig', last_reviewed_at=_utc(2025, 1, 1), review_due_at=_utc(2025, 7, 1),
        valid_from=_utc(2024, 1, 1), valid_until=_utc(2999, 12, 31, 23, 59, 59, 999999),
        frontmatter={'document_status': 'In Bearbeitung', 'answer_hint': 'Die Wartezeit beträgt 30 Tage.'},
    )
    _seed(db, 'spaeter', review_due_at=_NOW + timedelta(days=30), frontmatter={'document_status': 3, 'answer_hint': ''})
    hits = _hits()
    fields = ('review_state', 'last_reviewed_at', 'review_due_at', 'valid_from', 'valid_until', 'document_status',
              'answer_hint')
    assert [hits['faellig'][field] for field in fields] == [
        'review_due', '2025-01-01T00:00:00Z', '2025-07-01T00:00:00Z', '2024-01-01T00:00:00Z',
        '2999-12-31T23:59:59.999999Z', 'In Bearbeitung', 'Die Wartezeit beträgt 30 Tage.',
    ]
    assert hits['spaeter']['review_state'] == 'approved'
    assert (hits['spaeter']['document_status'], hits['spaeter']['answer_hint']) == (None, None)


@pytest.mark.parametrize('timeout_ms', [None, 5000])
@pytest.mark.parametrize('failure', ['error', 'late'])
def test_unreadable_metadata_costs_no_hit(db, monkeypatch, timeout_ms, failure):
    _seed(db, 'a', classification='public', review_due_at=_utc(2025, 7, 1))
    _hits()  # the columns have been seen
    look = search_service._has_document_metadata

    def fail(session):
        if not search_service._document_metadata_migrated:
            return look(session)  # before the search, for the filters
        if failure == 'late':
            raise TimeoutError
        session.execute(text('SELECT nope FROM documents'))

    monkeypatch.setattr(search_service, '_has_document_metadata', fail)
    body = _search(timeout_ms=timeout_ms)
    (hit,) = body['results']
    # Nothing is claimed that was not read: the document could be confidential.
    assert (hit['classification'], hit['review_state'], hit['review_due_at']) == ('confidential', None, None)
    assert body['trace']['index_version']
    assert body['trace']['metadata_unavailable'] is True
    # What the filter let through is at most that, whether or not it can be read again.
    for highest in ('public', 'internal', 'confidential'):
        body = _search(timeout_ms=timeout_ms, filters={'max_classification': highest})
        (hit,) = body['results']
        assert (hit['classification'], body['trace']['metadata_unavailable']) == (highest, True)
    # Only about hits that are returned.
    assert _search(timeout_ms=timeout_ms, allowed_collections=[])['trace']['metadata_unavailable'] is False
    monkeypatch.undo()
    body = _search(timeout_ms=timeout_ms)
    assert (body['results'][0]['classification'], body['trace']['metadata_unavailable']) == ('public', False)


# --- Weave-Knowledge has not migrated yet ----------------------------------------------


@pytest.fixture
def unmigrated(tmp_path, monkeypatch):
    """A database without the columns of migration 0015."""
    engine = create_engine(f'sqlite:///{tmp_path}/old.db', future=True)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as session:
        session.add(make_collection(slug='space'))
        _seed(session, 'a')
        _seed(session, 'b', frontmatter={'answer_hint': 'Ja.'})
    with engine.begin() as connection:
        connection.execute(text('ALTER TABLE collections DROP COLUMN classification'))
        for column in ('classification', 'last_reviewed_at', 'review_due_at', 'valid_from', 'valid_until'):
            connection.execute(text(f'ALTER TABLE documents DROP COLUMN {column}'))

    def override():
        with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    monkeypatch.setattr(search_service, '_document_metadata_migrated', False)
    yield sessions
    engine.dispose()


@pytest.mark.parametrize('timeout_ms', [None, 5000])
@pytest.mark.parametrize(
    ('filters', 'names'),
    [
        (None, ['a', 'b']),
        # No document has a validity period yet, so none is outside of it.
        ({'valid_at': '2026-12-16'}, ['a', 'b']),
        # Everything counts as internal, so nothing may be told to customers.
        ({'max_classification': 'internal', 'valid_at': '2026-12-16'}, ['a', 'b']),
        ({'max_classification': 'public'}, []),
        ({'max_classification': 'public', 'valid_at': '2026-12-16'}, []),
    ],
)
def test_search_works_before_the_columns_exist(unmigrated, timeout_ms, filters, names):
    body = _search(timeout_ms=timeout_ms, filters=filters)
    assert [hit['source_job_id'] for hit in body['results']] == names
    assert {(hit['classification'], hit['review_state']) for hit in body['results']} <= {('internal', None)}
    assert body['trace']['timed_out'] == [] and body['trace']['index_version']
    assert body['trace']['metadata_unavailable'] is False


def test_the_columns_are_noticed_without_a_restart(unmigrated):
    public = {'max_classification': 'public'}
    assert _hits(filters=public) == {}
    with unmigrated() as session:
        session.execute(text("ALTER TABLE collections ADD COLUMN classification VARCHAR(16) DEFAULT 'internal'"))
        session.execute(text("ALTER TABLE documents ADD COLUMN classification VARCHAR(16)"))
        for column in ('last_reviewed_at', 'review_due_at', 'valid_from', 'valid_until'):
            session.execute(text(f'ALTER TABLE documents ADD COLUMN {column} DATETIME'))
        session.execute(text("UPDATE documents SET classification = 'public' WHERE source_job_id = 'b'"))
        session.commit()
    assert list(_hits(filters=public)) == ['b']


@pytest.mark.parametrize('filters', [{'valid_at': '2026-12-16'}, {'max_classification': 'internal'}, None])
def test_a_rolled_back_weave_knowledge_is_noticed_without_a_restart(unmigrated, monkeypatch, filters):
    monkeypatch.setattr(search_service, '_document_metadata_migrated', True)  # seen before the rollback
    if filters:  # without them only the metadata of the hits is missing
        with pytest.raises(OperationalError):
            _search(filters=filters)
    else:
        assert {hit['classification'] for hit in _hits().values()} == {'confidential'}
    assert {hit['classification'] for hit in _hits(filters=filters).values()} == {'internal'}


def test_looking_for_the_columns_keeps_no_connection(unmigrated):
    with unmigrated() as session:
        search_service._effective_filters(session, SearchFilters(valid_at='2026-12-16'), None)
        assert not session.in_transaction()


def test_the_other_routes_do_not_need_the_columns(unmigrated):
    memory = client.post(
        '/api/v1/memory', headers=RUNTIME_HEADERS,
        json={'query': _TEXT, 'allowed_collections': ['space'], 'include_chunks': True},
    )
    assert memory.status_code == 200, memory.text
    assert len(memory.json()['search']['results']) == 2
    assert client.get('/api/v1/collections', headers=AUTH_HEADERS).status_code == 200


# --- index state ---------------------------------------------------------------------


def _index(**fields) -> tuple[str | None, str | None]:
    trace = _search(**fields)['trace']
    return trace['indexed_at'], trace['index_version']


def test_the_index_state_leaves_time_to_send_the_answer(db, monkeypatch):
    _seed(db, 'a')
    assert _index(timeout_ms=5000)[1]
    monkeypatch.setattr('app.api.search.SEND_RESERVE_SECONDS', 5)
    body = _search(timeout_ms=5000)
    assert body['results'] and body['trace']['index_version'] is None


def test_the_index_state_follows_the_searched_spaces(db):
    _seed(db, 'a', indexed_at=_utc(2026, 1, 1))
    _seed(db, 'b', indexed_at=_utc(2026, 2, 1), collection_slug='other')
    _seed(db, 'c', indexed_at=_utc(2026, 1, 15))
    indexed_at, version = _index(allowed_collections=['space'])
    assert indexed_at == '2026-01-15T00:00:00Z'
    assert _index(allowed_collections=['space']) == (indexed_at, version)
    assert _index()[0] == '2026-02-01T00:00:00Z'
    assert _index(allowed_collections=[])[0] is None

    # Another space does not matter; a withdrawn document is simply gone, and
    # here it was not even the latest one.
    db.query(Chunk).delete()
    db.query(Document).filter(Document.source_job_id == 'b').delete()
    db.commit()
    assert _index(allowed_collections=['space']) == (indexed_at, version)
    db.query(Document).filter(Document.source_job_id == 'a').delete()
    db.commit()
    assert _index(allowed_collections=['space'])[0] == indexed_at
    assert _index(allowed_collections=['space'])[1] != version
