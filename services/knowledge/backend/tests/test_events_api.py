"""Tests for POST /api/v1/events/ingest (app/api/events.py): signature
verification, event-type filtering, idempotent dedup on (job_id,
content_sha256), the block-recommendation branch, and the null-quality
warn-semantics branch.

`index_document.delay` is mocked at the app.api.events seam for every test
here (autouse fixture below) -- no real Celery/Redis is needed, mirroring
how Weave-Ingest's own tests/test_webhook_api.py mocks
app.api.webhook_routes.celery_app.send_task.
"""

import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from app.api import events as events_module
from app.core.config import settings
from app.models.models import Chunk, Collection, Document, DocumentStatus, IngestEvent
from app.services.collection_sync import CollectionSyncError
from tests.conftest import TestingSessionLocal, client

_URL = '/api/v1/events/ingest'


@pytest.fixture(autouse=True)
def _mock_index_document_delay(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(events_module.index_document, 'delay', mock)
    return mock


@pytest.fixture(autouse=True)
def _use_test_db_for_lazy_collection_sync(monkeypatch):
    # _ensure_collection_known opens its OWN session via app.core.db's
    # module-level SessionLocal (see that function's docstring on why it
    # can't reuse the request-scoped `db`) -- that SessionLocal is bound to
    # settings.database_url, NOT the TestClient's overridden get_db, so
    # every test touching a `collection` frontmatter field needs it
    # repointed at the same TestingSessionLocal/test.db everything else
    # here uses, same as tests/test_index_task.py does for
    # app.workers.tasks.SessionLocal.
    monkeypatch.setattr(events_module, 'SessionLocal', TestingSessionLocal)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    db = TestingSessionLocal()
    try:
        db.query(Document).delete()
        db.query(IngestEvent).delete()
        db.query(Collection).delete()
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize('override,expected_status', [(False, DocumentStatus.BLOCKED), (True, DocumentStatus.PENDING)])
def test_grade_c_requires_signed_override(override, expected_status, _mock_index_document_delay, monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'quality-test-secret')
    event = _event_payload(quality={'grade': 'C', 'recommendation': 'block'}, quality_override=override)
    response = _post(event)
    assert response.status_code in (200, 202), response.text
    with TestingSessionLocal() as db:
        document = db.query(Document).filter_by(source_job_id=event['job_id']).one()
        assert document.status == expected_status
        assert document.quality_grade == 'C'
        assert document.quality_recommendation == 'block'
    assert _mock_index_document_delay.called is override


def test_withdrawal_removes_document_and_prevents_late_release(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'withdrawal-test-secret')
    event = _event_payload()
    assert _post(event).status_code == 202
    with TestingSessionLocal() as db:
        document = db.query(Document).filter_by(source_job_id=event['job_id']).one()
        document_id = document.id
        document.markdown_body = 'obsolete content'
        db.add(Chunk(document_id=document.id, chunk_index=0, text='obsolete content', char_count=16))
        db.commit()
    withdrawal = {'event': 'document.withdrawn', 'job_id': event['job_id']}
    assert _post(withdrawal, signature=None).status_code == 401
    for _attempt in range(2):
        assert _post(withdrawal).json()['status'] == 'withdrawn'
    assert _post(event).json()['status'] == 'withdrawn'
    with TestingSessionLocal() as db:
        assert db.query(Document).filter_by(source_job_id=event['job_id']).first() is None
        assert db.query(Chunk).filter_by(document_id=document_id).count() == 0


def test_withdrawal_before_release_prevents_publication(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'withdrawal-test-secret')
    event = _event_payload()
    assert _post({'event': 'document.withdrawn', 'job_id': event['job_id']}).status_code == 200
    assert _post(event).json()['status'] == 'withdrawn'
    assert _post({'event': 'document.withdrawn', 'job_id': '../invalid'}).status_code == 400


def _sign(body: bytes, secret: str, timestamp: str, event_id: str) -> str:
    message = b'weave.ingest-event.v2\n' + f'{timestamp}\n{event_id}\n'.encode() + body
    return 'v2=' + hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()


def _event_payload(**overrides) -> dict:
    job_id = overrides.pop('job_id', None) or str(uuid.uuid4())
    release_id = overrides.pop('release_id', None) or str(uuid.uuid4())
    content_sha256 = overrides.pop('content_sha256', None) or 'a' * 64
    markdown_sha256 = overrides.pop('markdown_sha256', None) or 'b' * 64
    quality = overrides.pop(
        'quality',
        {
            'grade': 'A',
            'recommendation': 'allow',
            'signals': {
                'ocr_confidence': 0.95, 'confidence_sample_size': 340, 'structure_quality': 0.91,
                'noise_penalty': 0.03, 'text_quality': 0.97, 'field_validation': {},
            },
        },
    )
    frontmatter = overrides.pop(
        'frontmatter',
        {
            'source': f'{job_id}.pdf', 'original_filename': 'report.pdf', 'pages': 3,
            'profile': 'PP-OCRv6 small det + rec', 'profile_id': 'ppocrv6_small', 'mode': 'single',
            'job_id': job_id, 'document_version': 1, 'content_sha256': content_sha256,
            'uploaded_by': 'mathias', 'team': 'Kundenservice', 'department': 'Support',
            'tags': ['section-1', 'important'], 'processed_at': '2026-08-31T14:23:45Z', 'engine': 'paddleocr',
        },
    )
    payload = {
        'event': 'document.released',
        'timestamp': '2026-08-31T14:23:45.123456+00:00',
        'job_id': job_id,
        'document_version': 1,
        'previous_job_id': None,
        'lineage_id': job_id,
        'content_sha256': content_sha256,
        'original_filename': 'report.pdf',
        'markdown_url': f'/api/v1/portal/releases/{release_id}/download',
        'frontmatter': frontmatter,
        'quality': quality,
        'engine': 'paddleocr',
        'processed_at': '2026-08-31T14:23:45Z',
        'release_id': release_id,
        'markdown_sha256': markdown_sha256,
    }
    payload.update(overrides)
    return payload


def _post(
    payload: dict, *, secret: str | None = None, signature: str | None = '__auto__',
    timestamp: str | None = None, event_id: str | None = None,
):
    body = json.dumps(payload).encode('utf-8')
    timestamp = timestamp if timestamp is not None else str(int(time.time()))
    event_id = event_id if event_id is not None else uuid.uuid4().hex
    headers = {
        'Content-Type': 'application/json',
        events_module._TIMESTAMP_HEADER: timestamp,
        events_module._EVENT_ID_HEADER: event_id,
    }
    if signature == '__auto__':
        # Sign with whatever secret is configured unless the caller named one
        # explicitly. The route refuses unsigned events outright now, so an
        # unsigned default would only ever exercise the 503 path.
        effective = secret if secret is not None else settings.weave_ingest_webhook_secret
        if effective:
            headers[events_module._SIGNATURE_HEADER] = _sign(body, effective, timestamp, event_id)
    elif signature is not None:
        headers[events_module._SIGNATURE_HEADER] = signature
    return client.post(_URL, content=body, headers=headers)


def _get_document(source_job_id: str) -> Document | None:
    db = TestingSessionLocal()
    try:
        return db.query(Document).filter_by(source_job_id=source_job_id).one_or_none()
    finally:
        db.close()


# --- Signature verification ---------------------------------------------------


def test_missing_signature_header_returns_401_when_secret_configured(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(), secret=None, signature=None)
    assert resp.status_code == 401


def test_wrong_signature_returns_401(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(), signature='v2=' + '0' * 64)
    assert resp.status_code == 401


def test_non_ascii_signature_returns_401_not_500(monkeypatch):
    """A non-ASCII signature is a plain mismatch (401). Compared as str,
    `hmac.compare_digest` raised TypeError on it, which surfaced as a 500."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(), signature=('v2=' + '\u00e4' * 64).encode('utf-8'))
    assert resp.status_code == 401


def test_malformed_signature_header_returns_401(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(), signature='not-a-valid-header')
    assert resp.status_code == 401


def test_correct_signature_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    resp = _post(payload, secret='top-secret')
    assert resp.status_code == 202
    assert resp.json()['status'] == 'accepted'


# --- Body size ----------------------------------------------------


def test_oversized_event_body_is_413_before_signature_check(monkeypatch):
    """A declared oversized body is refused before the route buffers it or
    computes the HMAC -- also for an unauthenticated sender."""
    from app.main import MAX_REQUEST_BODY_BYTES

    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    verify = MagicMock()
    monkeypatch.setattr(events_module, '_verify_signature', verify)
    resp = client.post(_URL, content=b'x' * (MAX_REQUEST_BODY_BYTES + 1), headers={'Content-Type': 'application/json'})
    assert resp.status_code == 413
    assert resp.json() == {'detail': 'Request body too large'}
    verify.assert_not_called()


def test_chunked_oversized_event_body_is_413(monkeypatch):
    from app.main import MAX_REQUEST_BODY_BYTES

    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    verify = MagicMock()
    monkeypatch.setattr(events_module, '_verify_signature', verify)

    def _chunks():
        for _ in range(3):
            yield b'x' * (MAX_REQUEST_BODY_BYTES // 2)

    resp = client.post(_URL, content=_chunks(), headers={'Content-Type': 'application/json'})
    assert 'content-length' not in resp.request.headers
    assert resp.status_code == 413
    verify.assert_not_called()


def test_chunked_body_is_cut_off_while_streaming():
    """The route never receives more than the limit, however long the
    sender keeps streaming."""
    import asyncio

    from app.main import MAX_REQUEST_BODY_BYTES, BodySizeLimitMiddleware

    seen, sent = [], []

    async def app(scope, receive, send):
        while True:
            message = await receive()
            seen.append(len(message['body']))
            if not message.get('more_body'):
                break

    piece = MAX_REQUEST_BODY_BYTES // 4
    chunks = [{'type': 'http.request', 'body': b'x' * piece, 'more_body': True} for _ in range(10)]

    async def receive():
        return chunks.pop(0)

    async def send(message):
        sent.append(message)

    scope = {'type': 'http', 'method': 'POST', 'path': _URL, 'headers': []}
    asyncio.run(BodySizeLimitMiddleware(app)(scope, receive, send))
    assert sum(seen) <= MAX_REQUEST_BODY_BYTES
    assert sent[0]['type'] == 'http.response.start' and sent[0]['status'] == 413


def test_unsigned_event_is_rejected(monkeypatch):
    # A configured secret means an unsigned event is never accepted.
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(), secret=None, signature=None)
    assert resp.status_code == 401


# --- Event-type filtering ------------------------------------------------------


def test_non_document_processed_event_is_ignored(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post({'event': 'job.finished', 'job': {'id': 'x'}})
    assert resp.status_code == 204
    _mock_index_document_delay.assert_not_called()
    db = TestingSessionLocal()
    try:
        assert db.query(Document).count() == 0
        assert db.query(IngestEvent).count() == 0
    finally:
        db.close()


# --- FIX 2: collection.updated -> immediate resync ------------------------------
#
# An access revocation (read_teams shrinking) at Weave-Ingest must take
# effect immediately, not wait out the periodic collection_sync_tick (see
# app/api/events.py's _handle_collection_updated docstring and
# app/core/config.py's collection_sync_tick_seconds).


def test_collection_updated_event_triggers_an_immediate_sync(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock()
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    resp = _post({'event': 'collection.updated'})

    assert resp.status_code == 200
    assert resp.json() == {'status': 'ok'}
    sync_mock.assert_called_once()
    # Never touches the document.processed pipeline.
    _mock_index_document_delay.assert_not_called()


def test_collection_updated_event_requires_a_valid_signature(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock()
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    resp = _post({'event': 'collection.updated'}, secret=None, signature=None)

    assert resp.status_code == 401
    sync_mock.assert_not_called()


def test_collection_updated_event_actually_updates_the_local_mirror(monkeypatch):
    """End-to-end (no mocked sync_collections this time): a real registry
    fetch is triggered synchronously by the event, so a shrunk `read_teams`
    is reflected in the local `collections` mirror by the time this request
    returns -- no waiting for a tick."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    monkeypatch.setattr(settings, 'weave_ingest_base_url', 'https://weave.local')

    db = TestingSessionLocal()
    try:
        db.add(Collection(slug='handbuch', name='Handbuch', read_teams=['support', 'sales']))
        db.commit()
    finally:
        db.close()

    # Same canonical {'items': [...]} envelope as Weave-Ingest's real
    # CollectionRegistryResponse (see test_collection_sync.py) -- read_teams
    # has shrunk to just 'support', simulating a revoked 'sales' access.
    registry_payload = {
        'items': [{'slug': 'handbuch', 'name': 'Handbuch', 'description': None, 'read_teams': ['support']}]
    }
    with patch('app.services.collection_sync.httpx.get', return_value=MagicMock(
        status_code=200, json=lambda: registry_payload,
    )):
        resp = _post({'event': 'collection.updated'})

    assert resp.status_code == 200

    db = TestingSessionLocal()
    try:
        handbuch = db.get(Collection, 'handbuch')
        assert handbuch is not None
        assert handbuch.read_teams == ['support']
    finally:
        db.close()


def test_collection_updated_event_failed_sync_still_returns_200(monkeypatch, caplog):
    """A failing immediate sync (Weave-Ingest unreachable) must not push
    Weave-Ingest's webhook delivery into a retry loop -- only logged, still
    200 (see _handle_collection_updated's docstring)."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock(side_effect=CollectionSyncError('weave-ingest unreachable'))
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    with caplog.at_level('WARNING'):
        resp = _post({'event': 'collection.updated'})

    assert resp.status_code == 200
    sync_mock.assert_called_once()
    assert any('collection.updated' in record.getMessage() for record in caplog.records)


def test_collection_updated_event_does_not_write_an_ingest_event_row(monkeypatch):
    """No idempotency ledger entry for this event type -- it carries no
    job_id/content_sha256 to key one on, and a duplicate sync is harmless
    (see _handle_collection_updated's docstring)."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock()
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    _post({'event': 'collection.updated'})
    _post({'event': 'collection.updated'})

    assert sync_mock.call_count == 2  # both delivered, neither deduped
    db = TestingSessionLocal()
    try:
        assert db.query(IngestEvent).count() == 0
    finally:
        db.close()


def test_invalid_json_body_returns_400(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    body = b'not json at all'
    timestamp, event_id = str(int(time.time())), uuid.uuid4().hex
    resp = client.post(
        _URL,
        content=body,
        headers={
            'Content-Type': 'application/json',
            events_module._TIMESTAMP_HEADER: timestamp,
            events_module._EVENT_ID_HEADER: event_id,
            events_module._SIGNATURE_HEADER: _sign(body, 'top-secret', timestamp, event_id),
        },
    )
    assert resp.status_code == 400


def test_missing_required_field_returns_400(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    del payload['job_id']
    resp = _post(payload)
    assert resp.status_code == 400


# --- Idempotency ---------------------------------------------------------------


def test_processed_event_awaits_release_without_persistence(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = {'event': 'document.processed'}

    resp = _post(payload)

    assert resp.status_code == 200
    assert resp.json() == {'status': 'awaiting_release'}
    _mock_index_document_delay.assert_not_called()
    db = TestingSessionLocal()
    try:
        assert db.query(Document).count() == 0
        assert db.query(IngestEvent).count() == 0
    finally:
        db.close()


def test_released_event_owns_reserved_frontmatter_provenance(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload(frontmatter={
        'source': 'report.pdf',
        '_weave_release_id': str(uuid.uuid4()),
        '_weave_markdown_sha256': '0' * 64,
    })

    resp = _post(payload)

    assert resp.status_code == 202
    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.frontmatter['_weave_release_id'] == payload['release_id']
    assert document.frontmatter['_weave_markdown_sha256'] == payload['markdown_sha256']
    assert document.frontmatter['source'] == 'report.pdf'


def test_different_release_for_same_job_is_rejected_without_overwrite(
    monkeypatch, _mock_index_document_delay,
):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    first = _event_payload()
    assert _post(first).status_code == 202

    second = _event_payload(
        job_id=first['job_id'], release_id=str(uuid.uuid4()), markdown_sha256='c' * 64,
        content_sha256='d' * 64,
    )
    resp = _post(second)

    assert resp.status_code == 409
    document = _get_document(first['job_id'])
    assert document is not None
    assert document.frontmatter['_weave_release_id'] == first['release_id']
    assert document.content_sha256 == first['content_sha256']
    _mock_index_document_delay.assert_called_once()
    db = TestingSessionLocal()
    try:
        assert db.query(IngestEvent).filter_by(event_key=f"release:{second['release_id']}").count() == 0
    finally:
        db.close()


def test_duplicate_event_is_not_double_processed(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()

    first = _post(payload)
    assert first.status_code == 202
    assert first.json()['status'] == 'accepted'

    second = _post(payload)
    assert second.status_code == 200
    assert second.json() == {'status': 'duplicate'}

    # The first delivery queued the document; the duplicate must also
    # re-offer it because the first enqueue may have been lost after commit.
    assert _mock_index_document_delay.call_count == 2

    db = TestingSessionLocal()
    try:
        assert db.query(Document).filter_by(source_job_id=payload['job_id']).count() == 1
        assert db.query(IngestEvent).filter_by(event_key=f"release:{payload['release_id']}").count() == 1
    finally:
        db.close()


def test_enqueue_failure_after_commit_is_recovered_by_duplicate_delivery(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    enqueue = MagicMock(side_effect=[RuntimeError('redis down'), None])
    monkeypatch.setattr(events_module.index_document, 'delay', enqueue)

    # TestClient surfaces the server exception; in production this is the
    # required HTTP 500 that causes the outbox to redeliver.
    with pytest.raises(RuntimeError, match='redis down'):
        _post(payload)

    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.status == DocumentStatus.PENDING

    retry = _post(payload)
    assert retry.status_code == 200
    assert retry.json() == {'status': 'duplicate'}
    assert enqueue.call_count == 2


def test_duplicate_indexed_release_never_reenqueues(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    assert _post(payload).status_code == 202

    db = TestingSessionLocal()
    try:
        document = db.query(Document).filter_by(source_job_id=payload['job_id']).one()
        document.status = DocumentStatus.INDEXED
        db.commit()
    finally:
        db.close()

    retry = _post(payload)
    assert retry.status_code == 200
    assert retry.json() == {'status': 'duplicate'}
    _mock_index_document_delay.assert_called_once()


def test_reindex_flag_forces_reindex_of_an_already_indexed_release(monkeypatch, _mock_index_document_delay):
    """"Neu indizieren" (incident 2026-09-22): Ingest's reindex endpoint
    re-queues the SAME release (same release_id -> same event_key here), so
    the redelivery always lands in the duplicate-event branch -- it must
    still enqueue index_document with reindex=True even though the document
    is already INDEXED, unlike an ordinary (non-reindex) duplicate."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    assert _post(payload).status_code == 202

    db = TestingSessionLocal()
    try:
        document = db.query(Document).filter_by(source_job_id=payload['job_id']).one()
        document.status = DocumentStatus.INDEXED
        db.commit()
        document_id = str(document.id)
    finally:
        db.close()

    retry = _post(dict(payload, reindex=True))
    assert retry.status_code == 200
    assert retry.json() == {'status': 'duplicate'}
    assert _mock_index_document_delay.call_count == 2
    _mock_index_document_delay.assert_called_with(document_id, reindex=True)


def test_reindex_flag_does_not_bypass_blocked_document(monkeypatch, _mock_index_document_delay):
    """A document previously held back by the quality gate (status=BLOCKED)
    must stay un-indexed even when the same release is redelivered with
    reindex=True -- "Neu indizieren" is not a way around the quality block
    (see the BLOCKED exclusion comment in app/api/events.py)."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload(quality={'grade': 'C', 'recommendation': 'block', 'signals': {}})
    resp = _post(payload)
    assert resp.status_code == 200
    assert resp.json()['status'] == 'blocked'
    _mock_index_document_delay.assert_not_called()

    retry = _post(dict(payload, reindex=True))
    assert retry.status_code == 200
    assert retry.json() == {'status': 'duplicate'}
    _mock_index_document_delay.assert_not_called()

    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.status == DocumentStatus.BLOCKED


def test_duplicate_detection_keys_on_job_id_and_content_sha256_not_timestamp(monkeypatch):
    """A redelivery of the same (job_id, content_sha256) with a freshly
    rebuilt `timestamp` (exactly what Weave-Ingest's own retry does -- see
    build_document_processed_payload rebuilding it on every delivery
    attempt) must still be recognized as the same event."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    _post(payload)

    retried = dict(payload)
    retried['timestamp'] = '2026-08-31T15:00:00.000000+00:00'
    resp = _post(retried)
    assert resp.status_code == 200
    assert resp.json() == {'status': 'duplicate'}


# --- FINDING 1: source_job_id unique-constraint race ----------------------------


def test_concurrent_same_job_id_different_releases_returns_409(monkeypatch, _mock_index_document_delay):
    """Two released events for the SAME job_id but DIFFERENT releases can
    both pass event dedup before either inserts its Document. The loser of
    the source_job_id race must then be rejected conservatively, without
    overwriting the winning release.
    documents.source_job_id's own unique constraint. This simulates the
    loser's exact failure point: a colliding row committed by a concurrent
    session in the gap between this request's own SELECT and its own
    commit (see app/api/events.py's module docstring, FINDING 1)."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    job_id = str(uuid.uuid4())
    payload = _event_payload(job_id=job_id, content_sha256='a' * 64)
    winning_release_id = str(uuid.uuid4())

    real_commit = OrmSession.commit
    state = {'raced': False}

    def _racy_commit(self, *args, **kwargs):
        if not state['raced']:
            state['raced'] = True
            # This session already holds SQLite's single writer lock (from
            # the IngestEvent db.flush() earlier in the request) -- release
            # it first so the "concurrent" session below can actually write,
            # same as two truly separate connections/processes would not
            # block each other on a real database. Then simulate the
            # concurrent request winning the source_job_id race by
            # committing its own Document row for the same job_id, and
            # raise the exact failure this session's own commit would have
            # hit had it reached the database first (a real UNIQUE
            # violation, mocked here purely to sidestep SQLite's
            # same-process single-writer limitation).
            self.rollback()
            other = TestingSessionLocal()
            try:
                other.add(Document(
                    source_job_id=job_id, lineage_id=job_id, content_sha256='c' * 64, engine='paddleocr',
                    frontmatter={
                        '_weave_release_id': winning_release_id,
                        '_weave_markdown_sha256': 'c' * 64,
                    }, tags=[], processed_at=datetime.now(timezone.utc),
                ))
                real_commit(other)
            finally:
                other.close()
            raise IntegrityError('INSERT INTO documents (...)', {}, Exception('UNIQUE constraint failed: documents.source_job_id'))
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(OrmSession, 'commit', _racy_commit)

    resp = _post(payload)

    assert resp.status_code == 409

    db = TestingSessionLocal()
    try:
        documents = db.query(Document).filter_by(source_job_id=job_id).all()
        assert len(documents) == 1
        assert documents[0].content_sha256 == 'c' * 64
        assert documents[0].frontmatter['_weave_release_id'] == winning_release_id

        assert db.query(IngestEvent).filter_by(event_key=f"release:{payload['release_id']}").count() == 0
    finally:
        db.close()

    _mock_index_document_delay.assert_not_called()


# --- Block recommendation -------------------------------------------------------


def test_block_recommendation_creates_blocked_document_without_task(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload(quality={'grade': 'C', 'recommendation': 'block', 'signals': {}})

    resp = _post(payload)

    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'blocked'
    assert 'document_id' in body

    _mock_index_document_delay.assert_not_called()

    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.status == DocumentStatus.BLOCKED
    assert document.quality_recommendation == 'block'


# --- Null quality (warn semantics) ----------------------------------------------


def test_null_quality_is_indexed_like_warn(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload(quality={'grade': None, 'recommendation': None, 'signals': {}})

    resp = _post(payload)

    assert resp.status_code == 202
    assert resp.json()['status'] == 'accepted'

    _mock_index_document_delay.assert_called_once()

    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.status == DocumentStatus.PENDING
    # Raw wire value preserved verbatim -- None, not silently rewritten to
    # 'warn' -- only the *routing decision* (indexed vs. blocked) treats it
    # like 'warn'.
    assert document.quality_grade is None
    assert document.quality_recommendation is None


# --- Document upsert field mapping ----------------------------------------------


def test_accepted_document_denormalizes_frontmatter_fields(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()

    resp = _post(payload)
    assert resp.status_code == 202
    document_id = resp.json()['document_id']

    document = _get_document(payload['job_id'])
    assert document is not None
    assert str(document.id) == document_id
    assert document.team == 'Kundenservice'
    assert document.department == 'Support'
    assert document.tags == ['section-1', 'important']
    assert document.engine == 'paddleocr'
    assert document.content_sha256 == payload['content_sha256']
    assert document.markdown_url == payload['markdown_url']
    assert document.frontmatter == {
        **payload['frontmatter'],
        '_weave_release_id': payload['release_id'],
        '_weave_markdown_sha256': payload['markdown_sha256'],
    }
    assert document.previous_job_id is None

    _mock_index_document_delay.assert_called_once_with(document_id, reindex=False)


# --- FINDING 2: job_id/content_sha256 pattern validation -------------------------
#
# app/api/events.py converts every DocumentReleasedEvent ValidationError to
# 400 (not FastAPI's default 422) -- see that module's manual
# `except ValidationError: raise HTTPException(400, ...)` and the existing
# test_missing_required_field_returns_400 above, which this mirrors for
# consistency with this route's own established convention.


def test_job_id_must_be_a_uuid(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(job_id='not-a-uuid'))
    assert resp.status_code == 400


def test_content_sha256_must_be_64_lowercase_hex_chars(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(content_sha256='not-hex'))
    assert resp.status_code == 400


def test_content_sha256_rejects_uppercase_hex(monkeypatch):
    """The contract's sha256 is lowercase hex; an uppercase-hex value of the
    right length would otherwise silently be treated as a DIFFERENT
    dedup key than its lowercase form for the same underlying content."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    resp = _post(_event_payload(content_sha256='A' * 64))
    assert resp.status_code == 400


def test_release_id_and_markdown_sha256_are_validated(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    assert _post(_event_payload(release_id='not-a-uuid')).status_code == 400
    assert _post(_event_payload(markdown_sha256='A' * 64)).status_code == 400


def test_colliding_delimiter_shifted_payloads_are_both_rejected(monkeypatch):
    """job_id='X:Y' + content_sha256='Z' would build the exact same
    event_key string (f'{job_id}:{content_sha256}') as job_id='X' +
    content_sha256='Y:Z' if job_id/content_sha256 were unvalidated
    free-form strings -- silently merging two distinct documents'
    idempotency ledger entries. Requiring job_id to be UUID-shaped and
    content_sha256 to be exactly 64 hex chars makes every operand of that
    collision structurally invalid, so both variants are rejected long
    before an event_key is ever built."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    base_uuid = '11111111-1111-1111-1111-111111111111'
    colliding_a = _event_payload(job_id=f'{base_uuid}:aa', content_sha256='b' * 64)
    colliding_b = _event_payload(job_id=base_uuid, content_sha256='aa:' + 'b' * 64)

    assert _post(colliding_a).status_code == 400
    assert _post(colliding_b).status_code == 400


def test_valid_uuid_job_id_and_hex_sha256_are_still_accepted(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload(job_id=str(uuid.uuid4()), content_sha256='f' * 64)

    resp = _post(payload)

    assert resp.status_code == 202
    assert resp.json()['status'] == 'accepted'


# --- Collections (contract point 3): denormalization + lazy registry reload -----


def test_event_without_collection_leaves_collection_slug_none(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock()
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    payload = _event_payload()  # default frontmatter carries no 'collection' key
    resp = _post(payload)

    assert resp.status_code == 202
    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.collection_slug is None
    sync_mock.assert_not_called()


def test_event_with_already_known_collection_denormalizes_slug_without_syncing(
    monkeypatch, _mock_index_document_delay,
):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    db = TestingSessionLocal()
    try:
        db.add(Collection(slug='handbuch', name='Handbuch'))
        db.commit()
    finally:
        db.close()

    sync_mock = MagicMock()
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    payload = _event_payload()
    payload['frontmatter'] = dict(payload['frontmatter'], collection='handbuch', collection_name='Handbuch')
    resp = _post(payload)

    assert resp.status_code == 202
    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.collection_slug == 'handbuch'
    # Already in the local registry mirror -- no lazy reload needed.
    sync_mock.assert_not_called()


def test_event_with_unknown_collection_triggers_one_lazy_sync_and_still_indexes(
    monkeypatch, _mock_index_document_delay,
):
    """contract point 3: an unknown slug gets exactly one lazy-reload
    attempt; a document is still indexed regardless of the outcome. Here the
    lazy reload 'succeeds' (simulated by the fake sync itself inserting the
    row the caller is looking for), which is the common case: the new
    collection has just been created upstream and this is its first
    document."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')

    def _fake_sync(sync_db):
        sync_db.add(Collection(slug='brand-new', name='Brand New'))
        sync_db.commit()

    sync_mock = MagicMock(side_effect=_fake_sync)
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    payload = _event_payload()
    payload['frontmatter'] = dict(payload['frontmatter'], collection='brand-new')
    resp = _post(payload)

    assert resp.status_code == 202
    assert resp.json()['status'] == 'accepted'
    _mock_index_document_delay.assert_called_once()

    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.collection_slug == 'brand-new'
    sync_mock.assert_called_once()

    db = TestingSessionLocal()
    try:
        assert db.get(Collection, 'brand-new') is not None
    finally:
        db.close()


def test_event_with_unknown_collection_and_failed_lazy_sync_still_indexes(
    monkeypatch, _mock_index_document_delay, caplog,
):
    """contract point 3, the unhappy path: the lazy reload itself fails
    (Weave-Ingest unreachable, say) -- the document must STILL be indexed,
    only a warning gets logged. Search-time filtering over this collection
    is Weave-Retrieval's problem once the registry does eventually catch
    up, not something this webhook may block on."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    sync_mock = MagicMock(side_effect=CollectionSyncError('weave-ingest unreachable'))
    monkeypatch.setattr(events_module, 'sync_collections', sync_mock)

    payload = _event_payload()
    payload['frontmatter'] = dict(payload['frontmatter'], collection='still-unknown')

    with caplog.at_level('WARNING'):
        resp = _post(payload)

    assert resp.status_code == 202
    assert resp.json()['status'] == 'accepted'
    _mock_index_document_delay.assert_called_once()

    document = _get_document(payload['job_id'])
    assert document is not None
    # The slug is still recorded on the document even though the registry
    # doesn't (yet) know it -- see Document.collection_slug's docstring on
    # why there is no FK enforcing the opposite.
    assert document.collection_slug == 'still-unknown'
    sync_mock.assert_called_once()
    assert any('still-unknown' in record.getMessage() for record in caplog.records)


def test_blocked_document_still_gets_its_collection_slug(monkeypatch, _mock_index_document_delay):
    """A blocked document isn't indexed now, but it should still carry its
    collection for whenever it is eventually re-processed and accepted --
    see this module's own docstring on why step 5's denormalization doesn't
    branch on the block/accept outcome."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    db = TestingSessionLocal()
    try:
        db.add(Collection(slug='handbuch', name='Handbuch'))
        db.commit()
    finally:
        db.close()

    payload = _event_payload(quality={'grade': 'C', 'recommendation': 'block', 'signals': {}})
    payload['frontmatter'] = dict(payload['frontmatter'], collection='handbuch')

    resp = _post(payload)

    assert resp.status_code == 200
    assert resp.json()['status'] == 'blocked'
    document = _get_document(payload['job_id'])
    assert document is not None
    assert document.status == DocumentStatus.BLOCKED
    assert document.collection_slug == 'handbuch'
    _mock_index_document_delay.assert_not_called()


def test_unset_webhook_secret_refuses_events(monkeypatch):
    # Regression: an empty secret used to skip verification entirely, leaving
    # the route that writes into the index open to anyone who could reach it.
    from app.core.config import settings

    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', '')
    resp = client.post(
        '/api/v1/events/ingest',
        content=b'{"event":"document.processed"}',
        headers={'Content-Type': 'application/json'},
    )
    assert resp.status_code == 503
    assert 'misconfigured' in resp.json()['detail']


# --- Contract v2: signature context, freshness, replay -----------------


def test_v1_body_signature_is_refused(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    body = json.dumps(payload).encode('utf-8')
    v1 = 'sha256=' + hmac.new(b'top-secret', body, hashlib.sha256).hexdigest()
    assert _post(payload, signature=v1).status_code == 401


def test_foreign_secret_and_stale_timestamp_are_refused(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    assert _post(_event_payload(), secret='other-service-secret').status_code == 401
    assert _post(_event_payload(), timestamp=str(int(time.time()) - 120)).status_code == 401
    assert _post(_event_payload(), event_id='not-hex').status_code == 401


def test_replayed_event_id_is_refused(monkeypatch, replay_store):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload, event_id = _event_payload(), uuid.uuid4().hex
    assert _post(payload, event_id=event_id).status_code == 202
    assert _post(payload, event_id=event_id).status_code == 409
    assert replay_store.keys == {f'weave:knowledge:ingest-event:{event_id}': 300}
    # An at-least-once redelivery is a NEW signed request with its own id.
    assert _post(payload).json()['status'] == 'duplicate'


def test_unavailable_replay_store_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')

    class Down:
        def set(self, *args, **kwargs):
            raise ConnectionError('redis down')

    monkeypatch.setattr(events_module, '_replay_store', lambda: Down())
    payload = _event_payload()
    assert _post(payload).status_code == 503
    assert _get_document(payload['job_id']) is None


# --- Lineage -------------------------------------------------------------


def test_release_without_lineage_id_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    del payload['lineage_id']
    assert _post(payload).status_code == 400


def test_lineage_is_stored_canonically_and_contradictions_are_refused(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    v1 = _event_payload()
    assert _post(v1).status_code == 202
    lineage = v1['lineage_id']

    v2_job = str(uuid.uuid4())
    v2 = _event_payload(job_id=v2_job.upper(), document_version=2, previous_job_id=v1['job_id'], lineage_id=lineage.upper())
    assert _post(v2).status_code == 202
    assert _get_document(v2_job).lineage_id == lineage

    # Predecessor known here, but the event names another lineage.
    wrong = _event_payload(document_version=3, previous_job_id=v2_job, lineage_id=str(uuid.uuid4()))
    assert _post(wrong).status_code == 409
    # Same lineage and version, different job: a forked chain.
    fork = _event_payload(document_version=2, previous_job_id=v1['job_id'], lineage_id=lineage)
    refused = _post(fork)
    assert (refused.status_code, refused.json()['detail']) == (409, 'version already held by another job of this lineage')
    # A known job re-released under another lineage.
    moved = _event_payload(job_id=v1['job_id'], release_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()))
    assert _post(moved).status_code == 409
    with TestingSessionLocal() as db:
        assert db.query(Document).count() == 2


def test_superseded_version_is_never_reset(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    payload = _event_payload()
    assert _post(payload).status_code == 202
    with TestingSessionLocal() as db:
        document = db.query(Document).filter_by(source_job_id=payload['job_id']).one()
        document.status = DocumentStatus.SUPERSEDED
        db.commit()
    _mock_index_document_delay.reset_mock()
    refused = _post(payload)
    assert (refused.status_code, refused.json()['detail']) == (409, 'document version is superseded')
    assert _post({**payload, 'reindex': True}).status_code == 409
    with TestingSessionLocal() as db:
        db.query(IngestEvent).delete()  # a fresh delivery, not a dedup hit
        db.commit()
    assert _post(payload).status_code == 409
    assert _post({**payload, 'reindex': True}).status_code == 409
    assert _get_document(payload['job_id']).status == DocumentStatus.SUPERSEDED
    _mock_index_document_delay.assert_not_called()


# --- document.metadata ----------------------------------------------------------

_LIVE = {
    'classification': 'confidential',
    'last_reviewed_at': '2026-12-16T09:30:00+00:00',
    'review_due_at': '2027-06-16T00:00:00+00:00',
}
_LIVE_STORED = ('confidential', datetime(2026, 12, 16, 9, 30), datetime(2027, 6, 16))
_NO_LIVE = dict.fromkeys(_LIVE)


def _live_values(job_id: str) -> tuple:
    document = _get_document(job_id)
    return document.classification, document.last_reviewed_at, document.review_due_at


def _metadata(job_id: str, values: dict) -> dict:
    return {'event': 'document.metadata', 'job_id': job_id, **values}


def test_release_stores_the_live_values_and_the_validity(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    frontmatter = {'valid_from': '2026-01-01', 'valid_to': '2026-12-31T12:00:00+01:00', 'classification': 'public'}
    event = _event_payload(frontmatter=frontmatter, **_LIVE)
    assert _post(event).status_code == 202
    assert _live_values(event['job_id']) == _LIVE_STORED
    document = _get_document(event['job_id'])
    assert (document.valid_from, document.valid_until) == (datetime(2026, 1, 1), datetime(2026, 12, 31, 11))

    # An older Weave-Ingest sends none of the fields.
    plain = _event_payload(frontmatter=frontmatter)
    assert _post(plain).status_code == 202
    assert _live_values(plain['job_id']) == (None, None, None)


def test_redelivered_release_does_not_undo_a_later_metadata_event(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload()
    assert _post(event).status_code == 202
    assert _post(_metadata(event['job_id'], _LIVE)).status_code == 200
    assert _post(event).json()['status'] == 'duplicate'
    assert _live_values(event['job_id']) == _LIVE_STORED


@pytest.mark.parametrize('document_status', [DocumentStatus.INDEXED, DocumentStatus.SUPERSEDED])
def test_metadata_event_overwrites_all_values_without_an_index_run(
    monkeypatch, _mock_index_document_delay, document_status,
):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload()
    job_id = event['job_id']
    assert _post(event).status_code == 202
    with TestingSessionLocal() as db:
        db.query(Document).filter_by(source_job_id=job_id).update({'status': document_status})
        db.commit()
    before = _get_document(job_id)
    _mock_index_document_delay.reset_mock()

    # Job ids are stored in lower case.
    for _attempt in range(2):
        assert _post(_metadata(job_id.upper(), _LIVE)).status_code == 200
    assert _live_values(job_id) == _LIVE_STORED
    after = _get_document(job_id)
    assert (after.status, after.updated_at, after.frontmatter) == (document_status, before.updated_at, before.frontmatter)

    assert _post(_metadata(job_id, _NO_LIVE)).status_code == 200
    assert _live_values(job_id) == (None, None, None)
    _mock_index_document_delay.assert_not_called()


@pytest.mark.parametrize('unknown', ['secret', 'PUBLIC', '', 7, ['public']])
def test_unknown_classification_is_stored_as_internal_never_as_none(monkeypatch, unknown):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(classification=unknown)
    assert _post(event).status_code == 202
    assert _live_values(event['job_id'])[0] == 'internal'
    assert _post(_metadata(event['job_id'], _LIVE)).status_code == 200
    assert _post(_metadata(event['job_id'], {**_LIVE, 'classification': unknown})).status_code == 200
    assert _live_values(event['job_id'])[0] == 'internal'


def test_metadata_event_for_an_unknown_document_is_404_until_it_is_withdrawn(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    job_id = str(uuid.uuid4())
    assert _post(_metadata(job_id, _LIVE)).status_code == 404
    assert _post({'event': 'document.withdrawn', 'job_id': job_id}).status_code == 200
    response = _post(_metadata(job_id, _LIVE))
    assert (response.status_code, response.json()['status']) == (200, 'withdrawn')


@pytest.mark.parametrize('broken', [
    {'job_id': 'nope'}, {'last_reviewed_at': 'soon'}, {'review_due_at': '2027-06-16T00:00:00'},
    *({missing: ...} for missing in _LIVE),
])
def test_incomplete_metadata_event_changes_nothing(monkeypatch, broken):
    """A missing field must not read as null, which would delete the value."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(**_LIVE)
    assert _post(event).status_code == 202
    body = {**_metadata(event['job_id'], _NO_LIVE), **broken}
    body = {key: value for key, value in body.items() if value is not ...}
    assert _post(body).status_code == 400
    assert _live_values(event['job_id']) == _LIVE_STORED


def test_metadata_event_requires_a_valid_signature(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(**_LIVE)
    assert _post(event).status_code == 202
    assert _post(_metadata(event['job_id'], _NO_LIVE), secret='wrong').status_code == 401
    assert _live_values(event['job_id']) == _LIVE_STORED


# --- tags (document.released / document.metadata) -------------------------------


def _add_chunks(job_id: str, metas: list[dict]) -> None:
    with TestingSessionLocal() as db:
        document = db.query(Document).filter_by(source_job_id=job_id).one()
        for index, meta in enumerate(metas):
            db.add(Chunk(document_id=document.id, chunk_index=index, text=f'chunk {index}', char_count=7, meta=meta))
        db.commit()


def _tags_state(job_id: str) -> tuple:
    with TestingSessionLocal() as db:
        document = db.query(Document).filter_by(source_job_id=job_id).one()
        chunks = db.query(Chunk).filter_by(document_id=document.id).order_by(Chunk.chunk_index).all()
        return document.tags, document.live_tags, [chunk.meta for chunk in chunks]


@pytest.fixture
def _cleanup_chunks():
    yield
    with TestingSessionLocal() as db:
        db.query(Chunk).delete()
        db.commit()


def test_release_takes_the_live_tags_over_the_snapshot(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(tags=['Handbuch', 'neu'])
    assert _post(event).status_code == 202
    document = _get_document(event['job_id'])
    assert (document.tags, document.live_tags) == (['Handbuch', 'neu'], ['Handbuch', 'neu'])
    # The snapshot frontmatter is stored unchanged.
    assert document.frontmatter['tags'] == ['section-1', 'important']

    # [] is a value: no tags, whatever the snapshot says.
    empty = _event_payload(tags=[])
    assert _post(empty).status_code == 202
    assert (_get_document(empty['job_id']).tags, _get_document(empty['job_id']).live_tags) == ([], [])


@pytest.mark.parametrize('tags', [..., None])
def test_release_without_tags_keeps_the_snapshot_tags(monkeypatch, tags):
    """An older Weave-Ingest sends no `tags`; that is no reason for a 400."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload() if tags is ... else _event_payload(tags=tags)
    assert _post(event).status_code == 202
    document = _get_document(event['job_id'])
    assert (document.tags, document.live_tags) == (['section-1', 'important'], None)


@pytest.mark.usefixtures('_cleanup_chunks')
def test_metadata_event_writes_only_chunks_whose_tags_change(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(**_LIVE)
    job_id = event['job_id']
    assert _post(event).status_code == 202
    _add_chunks(job_id, [{'tags': ['neu']}, {'tags': ['alt']}, {'page_start': 2}])
    written = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('UPDATE chunks'):
            written.extend(parameters if executemany else [parameters])

    with TestingSessionLocal() as db:
        engine = db.get_bind()
    sa_event.listen(engine, 'before_cursor_execute', count)
    try:
        assert _post(_metadata(job_id, {**_LIVE, 'tags': ['neu']})).status_code == 200
        assert len(written) == 2
        assert _post(_metadata(job_id, {**_LIVE, 'tags': ['neu']})).status_code == 200
        assert len(written) == 2
    finally:
        sa_event.remove(engine, 'before_cursor_execute', count)
    assert _tags_state(job_id)[2] == [{'tags': ['neu']}, {'tags': ['neu']}, {'page_start': 2, 'tags': ['neu']}]


@pytest.mark.usefixtures('_cleanup_chunks')
def test_metadata_event_sets_the_live_tags_in_document_and_chunks(monkeypatch, _mock_index_document_delay):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(**_LIVE)
    job_id = event['job_id']
    assert _post(event).status_code == 202
    _add_chunks(job_id, [{'team': 'Kundenservice', 'tags': ['section-1', 'important']}, {'page_start': 2}])
    before = _get_document(job_id)
    _mock_index_document_delay.reset_mock()

    assert _post(_metadata(job_id, {**_LIVE, 'tags': ['Handbuch', 'neu']})).status_code == 200
    assert _tags_state(job_id) == (
        ['Handbuch', 'neu'], ['Handbuch', 'neu'],
        [{'team': 'Kundenservice', 'tags': ['Handbuch', 'neu']}, {'page_start': 2, 'tags': ['Handbuch', 'neu']}],
    )
    after = _get_document(job_id)
    assert (after.updated_at, after.frontmatter) == (before.updated_at, before.frontmatter)
    assert _live_values(job_id) == _LIVE_STORED

    # [] removes all tags: no `tags` key in the chunks, as build_chunk_meta does.
    assert _post(_metadata(job_id, {**_LIVE, 'tags': []})).status_code == 200
    assert _tags_state(job_id) == ([], [], [{'team': 'Kundenservice'}, {'page_start': 2}])
    _mock_index_document_delay.assert_not_called()


@pytest.mark.usefixtures('_cleanup_chunks')
@pytest.mark.parametrize('tags', [..., None])
def test_metadata_event_without_tags_leaves_them_alone(monkeypatch, tags):
    """An older Weave-Ingest sends no `tags`: classification and review
    dates change, the tags stay."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(tags=['alt'])
    job_id = event['job_id']
    assert _post(event).status_code == 202
    _add_chunks(job_id, [{'tags': ['alt']}])

    body = _metadata(job_id, _LIVE) if tags is ... else _metadata(job_id, {**_LIVE, 'tags': tags})
    assert _post(body).status_code == 200
    assert _live_values(job_id) == _LIVE_STORED
    assert _tags_state(job_id) == (['alt'], ['alt'], [{'tags': ['alt']}])


def test_metadata_event_cleans_the_tags(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload()
    job_id = event['job_id']
    assert _post(event).status_code == 202
    long_name = 'x' * 70
    tags = ['  Handbuch ', 'Handbuch', '', '   ', long_name, 'x' * 64, f'{"y" * 63} z'] + [f't{n}' for n in range(250)]
    assert _post(_metadata(job_id, {**_NO_LIVE, 'tags': tags})).status_code == 200
    stored, live, _chunks = _tags_state(job_id)
    # Stripped, clipped to 64 characters (and stripped again), blanks and
    # repetitions dropped, at most 200 entries.
    assert stored == live
    assert stored[:3] == ['Handbuch', 'x' * 64, 'y' * 63]
    assert stored[3:] == [f't{n}' for n in range(197)]
    assert len(stored) == 200


@pytest.mark.parametrize('broken', [[7], ['ok', None], 'Handbuch', {'name': 'Handbuch'}])
def test_metadata_event_with_invalid_tags_changes_nothing(monkeypatch, broken):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(tags=['alt'])
    assert _post(event).status_code == 202
    assert _post(_metadata(event['job_id'], {**_LIVE, 'tags': broken})).status_code == 400
    assert _tags_state(event['job_id'])[:2] == (['alt'], ['alt'])
    assert _live_values(event['job_id']) == (None, None, None)


def test_redelivered_release_does_not_undo_later_metadata_tags(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(tags=['alt'])
    assert _post(event).status_code == 202
    assert _post(_metadata(event['job_id'], {**_LIVE, 'tags': ['neu']})).status_code == 200
    assert _post(event).json()['status'] == 'duplicate'
    assert _tags_state(event['job_id'])[:2] == (['neu'], ['neu'])


def test_metadata_event_marks_the_space_overview_only_when_tags_change(monkeypatch):
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    event = _event_payload(tags=['alt'])
    job_id = event['job_id']
    assert _post(event).status_code == 202
    with TestingSessionLocal() as db:
        db.query(Document).filter_by(source_job_id=job_id).update({'collection_slug': 'handbuecher'})
        db.commit()
    touch = MagicMock()
    monkeypatch.setattr(events_module.memory, 'touch', touch)

    assert _post(_metadata(job_id, {**_LIVE, 'tags': ['alt']})).status_code == 200
    assert _post(_metadata(job_id, _LIVE)).status_code == 200
    touch.assert_not_called()
    assert _post(_metadata(job_id, {**_LIVE, 'tags': ['neu']})).status_code == 200
    touch.assert_called_once()
    assert touch.call_args.args[1] == 'handbuecher'


def test_release_without_tags_keeps_a_stored_live_value(monkeypatch, _mock_index_document_delay):
    """An event without `tags` (older or rolled-back Weave-Ingest) on a row
    that already has live tags keeps them in `documents.tags`, as the index
    run keeps them in the chunks."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'top-secret')
    first = _event_payload(tags=['live'])
    assert _post(first).status_code == 202
    with TestingSessionLocal() as db:
        # A row without stored release metadata (legacy) accepts a new release.
        document = db.query(Document).filter_by(source_job_id=first['job_id']).one()
        document.frontmatter = {key: value for key, value in document.frontmatter.items() if not key.startswith('_weave_')}
        db.commit()
    again = _event_payload(job_id=first['job_id'])
    assert _post(again).status_code == 202
    document = _get_document(first['job_id'])
    assert (document.tags, document.live_tags) == (['live'], ['live'])
