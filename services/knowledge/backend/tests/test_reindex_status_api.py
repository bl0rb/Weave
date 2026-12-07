"""Tests for GET /api/v1/internal/reindex/status (app/api/reindex.py) --
the progress projection Weave-Ingest's 'Vektoren neu berechnen' admin action
polls through its own reindex-status proxy."""

import uuid
from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.models.models import Chunk, Document, DocumentStatus
from tests.conftest import TestingSessionLocal, client

SECRET = 'reindex-status-secret'


@pytest.fixture(autouse=True)
def _use_secret(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_admin_token', SECRET)


@pytest.fixture(autouse=True)
def _cleanup_tables():
    yield
    db = TestingSessionLocal()
    try:
        db.query(Chunk).delete()
        db.query(Document).delete()
        db.commit()
    finally:
        db.close()


def _make_document(db, **overrides) -> Document:
    defaults = dict(
        source_job_id=str(uuid.uuid4()), lineage_id=str(uuid.uuid4()),
        content_sha256='e' * 64,
        engine='paddleocr',
        frontmatter={},
        tags=[],
        processed_at=datetime.now(timezone.utc),
        status=DocumentStatus.INDEXED,
    )
    defaults.update(overrides)
    document = Document(**defaults)
    db.add(document)
    db.commit()
    db.refresh(document)
    return document


def test_reindex_status_requires_token():
    response = client.get('/api/v1/internal/reindex/status')
    assert response.status_code == 401

    response = client.get('/api/v1/internal/reindex/status', headers={'Authorization': 'Bearer wrong'})
    assert response.status_code == 401


ADMIN_ROUTES = (
    ('POST', '/api/v1/internal/reindex'),
    ('GET', '/api/v1/internal/reindex/status'),
    ('GET', '/api/v1/internal/documents'),
    ('GET', '/api/v1/internal/stats'),
    ('GET', '/api/v1/internal/memory/status'),
    ('POST', '/api/v1/internal/memory/rebuild'),
)


def test_admin_routes_refuse_the_webhook_secret_and_ignore_the_old_header(monkeypatch):
    """Only `Authorization: Bearer KNOWLEDGE_ADMIN_TOKEN` opens the
    internal admin routes. The publication webhook secret is an HMAC key
    and never a bearer; X-Weave-Reindex-Token is not read at all, and the
    read API's KNOWLEDGE_API_TOKEN (the client's default header) is not
    accepted either."""
    monkeypatch.setattr(settings, 'weave_ingest_webhook_secret', 'publication-hmac-key')
    for method, url in ADMIN_ROUTES:
        hook_as_bearer = client.request(method, url, headers={'Authorization': 'Bearer publication-hmac-key'})
        assert hook_as_bearer.status_code == 401, url
        old_header = client.request(
            method, url, headers={'X-Weave-Reindex-Token': SECRET, 'Authorization': 'Bearer publication-hmac-key'},
        )
        assert old_header.status_code == 401, url
        assert client.request(method, url, headers={'X-Weave-Reindex-Token': SECRET}).status_code == 401, url


def test_reindex_status_unconfigured_service_token(monkeypatch):
    monkeypatch.setattr(settings, 'knowledge_admin_token', '')
    response = client.get('/api/v1/internal/reindex/status', headers={'Authorization': f'Bearer {SECRET}'})
    assert response.status_code == 503


def test_reindex_status_counts_documents_by_status():
    db = TestingSessionLocal()
    try:
        _make_document(db, status=DocumentStatus.INDEXED)
        _make_document(db, status=DocumentStatus.INDEXED)
        _make_document(db, status=DocumentStatus.PENDING)
        _make_document(db, status=DocumentStatus.FAILED)
    finally:
        db.close()

    response = client.get('/api/v1/internal/reindex/status', headers={'Authorization': f'Bearer {SECRET}'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['total'] == 4
    assert body['by_status']['indexed'] == 2
    assert body['by_status']['pending'] == 1
    assert body['by_status']['failed'] == 1
    assert body['newest_updated_at'] is not None


def test_reindex_refuses_env_defaults_while_control_plane_never_loaded(monkeypatch):
    """Neither a run nor its progress is computed against the
    environment's model while the admin's embedding settings could not be
    loaded yet."""
    from unittest.mock import patch

    import httpx

    from app.services import embeddings as embeddings_module

    monkeypatch.setattr(settings, 'chat_config_base_url', 'https://ingest.local')
    monkeypatch.setattr(settings, 'weave_ingest_api_token', 'svc')
    monkeypatch.setattr(embeddings_module, '_control_plane_loaded', False)
    headers = {'Authorization': f'Bearer {SECRET}'}
    with patch('app.services.embeddings.httpx.get', side_effect=httpx.ConnectError('down')), \
            patch('app.api.reindex.reindex_runs.claim') as claim:
        assert client.get('/api/v1/internal/reindex/status', headers=headers).status_code == 503
        assert client.post('/api/v1/internal/reindex', json={}, headers=headers).status_code == 503
    claim.assert_not_called()
    # Ingest passing its own configuration needs no control-plane read.
    with patch('app.services.embeddings.httpx.get', side_effect=httpx.ConnectError('down')):
        response = client.get('/api/v1/internal/reindex/status?model=m', headers=headers)
    assert response.status_code == 200
