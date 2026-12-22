"""Tests for app/services/collection_sync.py: registry upsert (create +
update-in-place), removal of a collection that vanished upstream, and error
classification (CollectionSyncError on a transport/status/shape failure).

httpx.get is mocked at the app.services.collection_sync seam, same
convention as tests/test_ingest_client.py mocking app.services.ingest_client.
httpx.get -- no real Weave-Ingest HTTP call happens anywhere here.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from app.core.config import settings
from app.models.models import Collection, RegistrySyncState
from app.services import collection_sync as collection_sync_module
from app.services.collection_sync import CollectionSyncError, fetch_job_collections, sync_collections
from app.workers import collection_sync_tasks
from tests.conftest import TestingSessionLocal


class _FakeResponse:
    def __init__(self, status_code: int, json_body=None) -> None:
        self.status_code = status_code
        self._json_body = json_body

    def json(self):
        if isinstance(self._json_body, Exception):
            raise self._json_body
        return self._json_body


def _db():
    return TestingSessionLocal()


def _cleanup():
    db = _db()
    try:
        db.query(Collection).delete()
        db.query(RegistrySyncState).delete()
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _around():
    _cleanup()
    yield
    _cleanup()


# --- URL construction -------------------------------------------------------------


def test_sync_requests_the_registry_endpoint_under_configured_base_url(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'svc-token')

    with patch(
        'app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, [])
    ) as mock_get:
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    mock_get.assert_called_once()
    args, kwargs = mock_get.call_args
    assert args[0] == 'https://weave.local/api/v1/collections/registry'
    assert kwargs['headers']['Authorization'] == 'Bearer svc-token'
    assert kwargs['follow_redirects'] is False


# --- Canonical response envelope ({'items': [...]}) -----------------------------
#
# Weave-Ingest's actual GET /api/v1/collections/registry response is NOT a
# bare JSON list -- it is `CollectionRegistryResponse` (see its
# backend/app/schemas/jobs.py), which wraps a list of
# `CollectionRegistryEntry` rows under an `items` key, exactly like every
# other list-returning endpoint over there (CollectionListResponse,
# JobListResponse, ...). The payload below is copied field-for-field off
# those two pydantic models, not reconstructed from memory:
#
#   class CollectionRegistryEntry(BaseModel):
#       slug: str
#       name: str
#       description: str | None = None
#       read_teams: list[str] = Field(default_factory=list)
#
#   class CollectionRegistryResponse(BaseModel):
#       items: list[CollectionRegistryEntry] = Field(default_factory=list)


def test_sync_accepts_the_canonical_items_envelope(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = {
        'items': [
            {'slug': 'handbuch', 'name': 'Handbuch', 'description': 'Interne Doku', 'read_teams': ['support']},
            {'slug': 'public', 'name': 'Public', 'description': None, 'read_teams': []},
        ]
    }

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            count = sync_collections(db)
        finally:
            db.close()

    assert count == 2
    db = _db()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch is not None
        assert handbuch.name == 'Handbuch'
        assert handbuch.read_teams == ['support']
        assert db.get(Collection, 'public') is not None
    finally:
        db.close()


def test_sync_accepts_an_empty_items_envelope(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    db = _db()
    try:
        db.add(Collection(slug='stale', name='Stale'))
        db.commit()
    finally:
        db.close()

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, {'items': []})):
        db = _db()
        try:
            count = sync_collections(db)
        finally:
            db.close()

    assert count == 0
    db = _db()
    try:
        assert db.query(Collection).count() == 0
    finally:
        db.close()


def test_sync_rejects_an_object_payload_without_an_items_list(monkeypatch):
    """An object payload is only valid in the canonical `{'items': [...]}`
    shape -- an object missing (or misshaping) `items` is still a malformed
    response, not silently treated as an empty registry."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, {'not': 'items'})):
        db = _db()
        try:
            with pytest.raises(CollectionSyncError):
                sync_collections(db)
        finally:
            db.close()


# --- Upsert behavior ----------------------------------------------------------------


def test_sync_creates_new_collections(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [
        {'slug': 'handbuch', 'name': 'Handbuch', 'description': 'Interne Doku', 'read_teams': ['support']},
        {'slug': 'public', 'name': 'Public', 'description': None, 'read_teams': []},
    ]

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            count = sync_collections(db)
        finally:
            db.close()

    assert count == 2

    db = _db()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch is not None
        assert handbuch.name == 'Handbuch'
        assert handbuch.description == 'Interne Doku'
        assert handbuch.read_teams == ['support']
        assert handbuch.synced_at is not None

        public = db.get(Collection, 'public')
        assert public is not None
        assert public.read_teams == []
    finally:
        db.close()


def test_sync_updates_an_existing_collection_in_place(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    db = _db()
    try:
        db.add(Collection(
            slug='handbuch', name='Old Name', description='Old', read_teams=['old-team'],
            synced_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
        ))
        db.commit()
    finally:
        db.close()

    payload = [{'slug': 'handbuch', 'name': 'New Name', 'description': 'New', 'read_teams': ['new-team']}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        rows = db.query(Collection).all()
        assert len(rows) == 1  # updated in place, not duplicated
        handbuch = rows[0]
        assert handbuch.name == 'New Name'
        assert handbuch.description == 'New'
        assert handbuch.read_teams == ['new-team']
        assert handbuch.synced_at.replace(tzinfo=timezone.utc) > datetime(2020, 1, 1, tzinfo=timezone.utc)
    finally:
        db.close()


def test_sync_removes_a_collection_that_vanished_upstream(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    db = _db()
    try:
        db.add(Collection(slug='still-here', name='Still Here'))
        db.add(Collection(slug='deleted-upstream', name='Gone'))
        db.commit()
    finally:
        db.close()

    payload = [{'slug': 'still-here', 'name': 'Still Here', 'description': None, 'read_teams': []}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        assert db.get(Collection, 'still-here') is not None
        assert db.get(Collection, 'deleted-upstream') is None
    finally:
        db.close()


def test_sync_with_empty_registry_removes_every_local_collection(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    db = _db()
    try:
        db.add(Collection(slug='only-one', name='Only One'))
        db.commit()
    finally:
        db.close()

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, [])):
        db = _db()
        try:
            count = sync_collections(db)
        finally:
            db.close()

    assert count == 0
    db = _db()
    try:
        assert db.query(Collection).count() == 0
    finally:
        db.close()


def test_sync_missing_optional_fields_fall_back_to_defaults(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'slug': 'minimal'}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        minimal = db.get(Collection, 'minimal')
        assert minimal is not None
        assert minimal.name == 'minimal'  # falls back to the slug
        assert minimal.description is None
        assert minimal.read_teams == []
    finally:
        db.close()


# --- Error classification -----------------------------------------------------------


def test_sync_raises_collection_sync_error_on_non_200_status(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(500)):
        db = _db()
        try:
            with pytest.raises(CollectionSyncError):
                sync_collections(db)
        finally:
            db.close()


def test_sync_raises_collection_sync_error_on_transport_failure(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.collection_sync.httpx.get', side_effect=httpx.ConnectError('refused')):
        db = _db()
        try:
            with pytest.raises(CollectionSyncError):
                sync_collections(db)
        finally:
            db.close()


def test_sync_raises_collection_sync_error_on_non_list_payload(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, {'not': 'a list'})):
        db = _db()
        try:
            with pytest.raises(CollectionSyncError):
                sync_collections(db)
        finally:
            db.close()


# --- visibility / read_users -----------------------------------------------------


def test_sync_persists_visibility_and_read_users_verbatim(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [
        {
            'slug': 'handbuch', 'name': 'Handbuch', 'description': 'Interne Doku',
            'visibility': 'restricted', 'read_teams': ['support'], 'read_users': ['user-1'],
        },
    ]

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch.visibility == 'restricted'
        assert handbuch.read_users == ['user-1']
    finally:
        db.close()


def test_sync_treats_missing_visibility_as_restricted_even_with_empty_read_teams(monkeypatch):
    """A registry entry without `visibility` is never public --
    no fallback to the pre-`visibility` contract (fail closed)."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'slug': 'public', 'name': 'Public', 'description': None, 'read_teams': []}]

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        public = db.get(Collection, 'public')
        assert public.visibility == 'restricted'
        assert public.read_users == []
    finally:
        db.close()


def test_sync_treats_missing_visibility_as_restricted_with_read_teams(monkeypatch):
    """Same missing-`visibility` case with a team grant: restricted."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'read_teams': ['support']}]

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch.visibility == 'restricted'
        assert handbuch.read_users == []
    finally:
        db.close()


def test_sync_raises_collection_sync_error_on_entry_missing_slug(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'name': 'No Slug Here'}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            with pytest.raises(CollectionSyncError):
                sync_collections(db)
        finally:
            db.close()


# --- fetch_job_collections (reconcile-collections, F41) ---------------------------


def test_fetch_job_collections_requests_fixed_path_with_job_ids_as_params(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local/')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'svc-token')
    body = {'items': [{'job_id': 'job-1', 'collection': 'handbuch', 'collection_name': 'Handbuch'}]}

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, body)) as mock_get:
        result = fetch_job_collections(['job-1', 'job-2'])

    assert result == {'job-1': ('handbuch', 'Handbuch')}
    args, kwargs = mock_get.call_args
    assert args[0] == 'https://weave.local/api/v1/collections/registry/jobs'
    assert kwargs['params'] == {'job_id': ['job-1', 'job-2']}
    assert kwargs['headers']['Authorization'] == 'Bearer svc-token'
    assert kwargs['follow_redirects'] is False


def test_fetch_job_collections_ignores_job_ids_that_were_not_requested(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    body = {'items': [{'job_id': 'other', 'collection': 'handbuch', 'collection_name': 'Handbuch'}]}
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, body)):
        assert fetch_job_collections(['job-1']) == {}


@pytest.mark.parametrize('response', [
    _FakeResponse(503, {}),
    _FakeResponse(200, ValueError('not json')),
    _FakeResponse(200, {'items': [{'job_id': 'job-1'}]}),
])
def test_fetch_job_collections_raises_collection_sync_error(monkeypatch, response):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    with patch('app.services.collection_sync.httpx.get', return_value=response):
        with pytest.raises(CollectionSyncError):
            fetch_job_collections(['job-1'])


# --- memory_cards_enabled (per-space knowledge cards) -----------------------------


def test_sync_mirrors_memory_cards_enabled_and_defaults_to_off(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'slug': 'an', 'memory_cards_enabled': True}, {'slug': 'alt'}, {'slug': 'kaputt', 'memory_cards_enabled': 'ja'}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        assert {c.slug: c.memory_cards_enabled for c in db.query(Collection).all()} == {
            'an': True, 'alt': False, 'kaputt': False,
        }
    finally:
        db.close()


def test_sync_mirrors_chat_only_and_defaults_to_off(monkeypatch):
    """"Nur im Chat" is copied as given; a missing or non-boolean value is
    off, and switching it back off in the registry clears it here too."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    payload = [{'slug': 'intern', 'chat_only': True}, {'slug': 'alt'}, {'slug': 'kaputt', 'chat_only': 'ja'}]
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
        db = _db()
        try:
            sync_collections(db)
        finally:
            db.close()

    db = _db()
    try:
        assert {c.slug: c.chat_only for c in db.query(Collection).all()} == {
            'intern': True, 'alt': False, 'kaputt': False,
        }
    finally:
        db.close()

    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, [{'slug': 'intern'}])):
        db = _db()
        try:
            sync_collections(db)
            assert db.get(Collection, 'intern').chat_only is False
        finally:
            db.close()


def test_sync_mirrors_classification_and_defaults_to_internal(monkeypatch):
    """Missing or unknown is 'internal', never the last or a looser value."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')

    def _sync(payload) -> dict[str, str]:
        with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
            db = _db()
            try:
                sync_collections(db)
                return {c.slug: c.classification for c in db.query(Collection).all()}
            finally:
                db.close()

    assert _sync([
        {'slug': 'kunden', 'classification': 'public'}, {'slug': 'intern', 'classification': 'internal'},
        {'slug': 'geheim', 'classification': 'confidential'}, {'slug': 'alt', 'visibility': 'public'},
        {'slug': 'neu', 'classification': 'PUBLIC'}, {'slug': 'kaputt', 'classification': ['public']},
    ]) == {
        'kunden': 'public', 'intern': 'internal', 'geheim': 'confidential',
        'alt': 'internal', 'neu': 'internal', 'kaputt': 'internal',
    }
    assert _sync([{'slug': 'kunden'}, {'slug': 'geheim', 'classification': 'public'}]) == {
        'kunden': 'internal', 'geheim': 'public',
    }


def test_sync_switching_cards_off_deletes_them_and_on_marks_the_space(monkeypatch):
    import uuid

    from app.models.models import Document, DocumentStatus, KnowledgeCard, KnowledgeMemory

    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    now = datetime.now(timezone.utc)
    db = _db()
    try:
        db.add_all([
            Collection(slug='aus', name='aus', memory_cards_enabled=True, synced_at=now),
            Collection(slug='an', name='an', memory_cards_enabled=False, synced_at=now),
            Collection(slug='weg', name='weg', memory_cards_enabled=True, synced_at=now),
        ])
        for slug in ('aus', 'an', 'weg'):
            document = Document(
                source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()), content_sha256='a' * 64, engine='paddleocr', collection_slug=slug,
                processed_at=now, status=DocumentStatus.INDEXED,
            )
            db.add(document)
            db.flush()
            db.add(KnowledgeMemory(kind='document', collection_slug=slug, document_id=document.id, cards_sha256='b' * 64))
            db.add(KnowledgeMemory(kind='collection', collection_slug=slug))
            db.add(KnowledgeCard(
                collection_slug=slug, document_id=document.id, source_document_ids=[str(document.id)],
                card_sha256='c' * 64, question='F?', answer='A.', keywords=[],
            ))
        db.commit()
        payload = [{'slug': 'aus', 'memory_cards_enabled': False}, {'slug': 'an', 'memory_cards_enabled': True}]
        with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
            sync_collections(db)

        assert {card.collection_slug for card in db.query(KnowledgeCard).all()} == {'an'}
        documents = {row.collection_slug: row.cards_sha256 for row in db.query(KnowledgeMemory).filter_by(kind='document')}
        assert documents == {'aus': None, 'an': 'b' * 64}
        states = {row.collection_slug: row.dirty_since is not None for row in db.query(KnowledgeMemory).filter_by(kind='collection')}
        assert states == {'aus': False, 'an': True}
    finally:
        db.query(KnowledgeCard).delete()
        db.query(KnowledgeMemory).delete()
        db.query(Document).delete()
        db.commit()
        db.close()


# --- order of overlapping syncs --------------------------------------


def test_an_older_sync_never_overwrites_a_newer_one(monkeypatch):
    """Sync A starts first and fetches the registry while team `support`
    may still read; sync B starts later, after the revocation, and commits
    first. A's late result must be discarded, not restore the grant."""
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')
    t0 = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    before = [{'slug': 'handbuch', 'name': 'Handbuch', 'visibility': 'restricted', 'read_teams': ['support']}]
    after = [{'slug': 'handbuch', 'name': 'Handbuch', 'visibility': 'restricted', 'read_teams': []}]

    def run(started_at, payload):
        monkeypatch.setattr(collection_sync_module, '_database_now', lambda _db: started_at)
        with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, payload)):
            db = _db()
            try:
                sync_collections(db)
            finally:
                db.close()

    run(t0.replace(second=5), after)  # B: started later, applied first
    run(t0, before)  # A: started earlier, finished later

    db = _db()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch.read_teams == []
        assert db.get(RegistrySyncState, 1).started_at.replace(tzinfo=timezone.utc) == t0.replace(second=5)
    finally:
        db.close()

    run(t0.replace(second=9), before)  # a genuinely newer sync still applies
    db = _db()
    try:
        assert db.get(Collection, 'handbuch').read_teams == ['support']
    finally:
        db.close()


# --- Refresh from the API process, independent of the worker's queue ------------


class _Rounds:
    def __init__(self, rounds: int = 1) -> None:
        self.rounds = rounds
        self.waits: list[float] = []

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return len(self.waits) > self.rounds


def _mirror_synced(age: timedelta) -> datetime:
    synced_at = datetime.now(timezone.utc) - age
    db = _db()
    try:
        db.add(Collection(slug='handbuch', name='Handbuch', read_teams=[], read_users=[], synced_at=synced_at))
        db.add(RegistrySyncState(id=1, started_at=synced_at))
        db.commit()
    finally:
        db.close()
    return synced_at


def _synced_at() -> datetime:
    db = _db()
    try:
        return db.get(Collection, 'handbuch').synced_at.replace(tzinfo=timezone.utc)
    finally:
        db.close()


@pytest.fixture
def refresh_loop(monkeypatch):
    monkeypatch.setattr(collection_sync_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(settings, 'collection_sync_tick_seconds', 60)
    return collection_sync_tasks.keep_mirror_fresh


_REGISTRY = [{'slug': 'handbuch', 'name': 'Handbuch', 'visibility': 'public'}]


def test_a_mirror_no_tick_refreshed_is_synced_by_the_loop(refresh_loop):
    before = _mirror_synced(timedelta(minutes=5))
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, _REGISTRY)) as mock_get:
        refresh_loop(_Rounds())
    mock_get.assert_called_once()
    assert _synced_at() > before + timedelta(minutes=4)


def test_a_fresh_mirror_is_left_to_the_tick(refresh_loop):
    before = _mirror_synced(timedelta(minutes=2))
    with patch('app.services.collection_sync.httpx.get') as mock_get:
        refresh_loop(_Rounds())
    mock_get.assert_not_called()
    assert _synced_at() == before


@pytest.mark.parametrize('failure', [httpx.ConnectError('down'), RuntimeError('unexpected')])
def test_a_failed_refresh_does_not_end_the_loop(refresh_loop, failure):
    before = _mirror_synced(timedelta(minutes=5))
    responses = [failure, _FakeResponse(200, _REGISTRY)]
    with patch('app.services.collection_sync.httpx.get', side_effect=responses) as mock_get:
        refresh_loop(_Rounds(rounds=2))
    assert mock_get.call_count == 2
    assert _synced_at() > before


@pytest.mark.parametrize('tick_seconds', [1, 60, 300])
def test_the_refresh_comes_before_retrieval_gives_up_on_the_mirror(refresh_loop, monkeypatch, tick_seconds):
    monkeypatch.setattr(settings, 'collection_sync_tick_seconds', tick_seconds)
    stop = _Rounds()
    _mirror_synced(timedelta(minutes=11))
    with patch('app.services.collection_sync.httpx.get', return_value=_FakeResponse(200, _REGISTRY)) as mock_get:
        refresh_loop(stop)
    mock_get.assert_called_once()
    assert max(stop.waits) <= 60


def test_the_api_runs_the_refresh_loop_and_stops_it(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    running, stopped = threading.Event(), threading.Event()

    def loop(stop):
        running.set()
        stop.wait(10)
        stopped.set()

    monkeypatch.setattr(main, 'keep_mirror_fresh', loop)
    with TestClient(main.app):
        assert running.wait(5)
        assert not stopped.is_set()
    assert stopped.is_set()
