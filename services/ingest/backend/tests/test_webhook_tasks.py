"""Outbound webhook delivery: signature correctness and payload shape
(app/services/webhooks.py), the deliver_webhook worker task's happy path /
final-4xx / retried-5xx paths (app/workers/webhook_tasks.py), and the
job-completion dispatch hook (app/workers/tasks.py's process_job) creating a
delivery only when the job/run was itself configured with a
webhook_connection_id -- never a fan-out to every connection subscribed to
the event -- and never breaking job completion on a webhook failure.

Also covers 'document.processed' (contracts/events/document.processed.md):
its payload shape (frontmatter parsed back out of result_markdown, the real
quality_gate signals, markdown_url instead of inline markdown), that it rides
the exact same dispatch/delivery/signature machinery as job.finished, and
that it is excluded for benchmark variant jobs the same way job.finished
already is (per-task opt-in -- see dispatch_job_event's docstring).

Drives deliver_webhook directly against the shared sqlite test DB
(SessionLocal monkeypatched to conftest's TestingSessionLocal);
send_webhook_request is mocked at the
app.workers.webhook_tasks seam so no real network is needed.
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import delete

from app.core.config import settings
from app.models.models import BenchmarkRun, Collection, CollectionGrant, ImportRun, Job, JobStatus, User, WebhookConnection, WebhookDelivery
from app.services import security, webhooks
from app.services.webhooks import (
    build_document_processed_payload,
    build_job_payload,
    build_run_payload,
    send_webhook_request,
)
from app.workers import webhook_tasks
from app.workers.webhook_tasks import deliver_webhook
from tests.conftest import TestingSessionLocal, add_legacy_collection, create_test_user, stored_upload


@pytest.fixture()
def db_session(monkeypatch):
    monkeypatch.setattr(webhook_tasks, 'SessionLocal', TestingSessionLocal)
    return TestingSessionLocal()


def _make_connection(db, owner_id: str, *, events=('job.finished', 'job.failed'), secret: str | None = None, enabled: bool = True) -> WebhookConnection:
    connection = WebhookConnection(
        owner_id=owner_id,
        name='n8n',
        url='https://n8n.example.com/webhook/abc',
        events=list(events),
        enabled=enabled,
        secret_encrypted=security.encrypt_webhook_secret(secret) if secret else None,
    )
    db.add(connection)
    db.commit()
    db.refresh(connection)
    return connection


def _make_job(
    db, owner_id: str | None, *, status=JobStatus.FINISHED, filename='report.pdf', markdown='hello',
    error_message=None, tags=None, webhook_connection_id: str | None = None,
) -> Job:
    settings_info = {'profile_id': 'ppocrv6_small', 'folder': 'inbox', 'subfolder': 'q3'}
    if webhook_connection_id:
        settings_info['webhook_connection_id'] = webhook_connection_id
    job = Job(
        original_filename=filename,
        upload_path=f'/tmp/{filename}',
        status=status,
        result_markdown=markdown if status == JobStatus.FINISHED else None,
        error_message=error_message,
        owner_id=owner_id,
        document_version=1,
        content_sha256='deadbeef' * 8,
        processing_info={'settings': settings_info},
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _quality_gate(grade: str = 'A', recommendation: str = 'allow', **signal_overrides) -> dict:
    """A realistic app/services/quality_gate.evaluate_document_quality
    return value -- the real 'signals' keys (ocr_confidence,
    confidence_sample_size, structure_quality, noise_penalty, text_quality,
    field_validation), not the placeholder shape an earlier contract draft
    had (text_extraction_confidence/layout_preservation/language_detection)."""
    signals = {
        'ocr_confidence': 0.95,
        'confidence_sample_size': 120,
        'structure_quality': 0.9,
        'noise_penalty': 0.02,
        'text_quality': 0.98,
        'field_validation': {},
    }
    signals.update(signal_overrides)
    return {'grade': grade, 'score': 0.95, 'recommendation': recommendation, 'issues': [], 'signals': signals}


def _frontmatter_markdown(data: dict, body: str = '# Report\n\nhello world') -> str:
    """A markdown result exactly as app/services/paddle_service.py's
    _build_rag_frontmatter / _prepend_frontmatter write one:
    '---\\n<yaml>---\\n\\n<body>'."""
    dumped = yaml.safe_dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    return f'---\n{dumped}---\n\n{body}'


def _make_run(db, owner_id: str | None, *, webhook_connection_id: str | None = None, pages_imported: int = 0, pages_failed: int = 0) -> ImportRun:
    options: dict = {}
    if webhook_connection_id:
        options['webhook_connection_id'] = webhook_connection_id
    run = ImportRun(
        owner_id=owner_id, kind='confluence', scope_type='space', scope_value='ENG',
        options=options, state={'frontier': [], 'visited': {}, 'errors': []},
        pages_imported=pages_imported, pages_failed=pages_failed,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def _make_delivery(
    db, connection: WebhookConnection, *,
    job_id: str | None = None, import_run_id: str | None = None, collection_id: str | None = None,
    event: str = 'job.finished',
) -> WebhookDelivery:
    delivery = WebhookDelivery(
        connection_id=connection.id,
        connection_name=connection.name,
        owner_id=connection.owner_id,
        event=event,
        job_id=job_id,
        import_run_id=import_run_id,
        collection_id=collection_id,
        status='pending',
    )
    db.add(delivery)
    db.commit()
    db.refresh(delivery)
    return delivery


# --- send_webhook_request: signature correctness -----------------------------

def test_send_webhook_request_signs_body_with_known_secret() -> None:
    payload = {'event': 'job.finished', 'timestamp': '2026-08-25T00:00:00+00:00'}
    secret = 'shh-its-a-secret'

    captured = {}

    class _FakeResponse:
        status_code = 200
        body = b'{}'

    def _fake_safe_fetch(url, *, method, headers, body, timeout, total_timeout, max_bytes, allowed_private_hosts):
        captured['headers'] = headers
        captured['body'] = body
        return _FakeResponse()

    with patch('app.services.webhooks.safe_fetch', side_effect=_fake_safe_fetch):
        http_status, error_message = send_webhook_request(
            'https://example.com/hook', payload, secret, allowed_private_hosts=frozenset()
        )

    assert http_status == 200
    assert error_message is None
    assert captured['headers']['X-Weave-Ingest-Event'] == 'job.finished'
    expected_hex = hmac.new(secret.encode('utf-8'), captured['body'], hashlib.sha256).hexdigest()
    assert captured['headers']['X-Weave-Ingest-Signature'] == f'sha256={expected_hex}'


def test_send_webhook_request_no_secret_sends_no_signature_header() -> None:
    payload = {'event': 'job.failed'}
    captured = {}

    class _FakeResponse:
        status_code = 200
        body = b'{}'

    def _fake_safe_fetch(url, *, method, headers, body, timeout, total_timeout, max_bytes, allowed_private_hosts):
        captured['headers'] = headers
        return _FakeResponse()

    with patch('app.services.webhooks.safe_fetch', side_effect=_fake_safe_fetch):
        send_webhook_request('https://example.com/hook', payload, None, allowed_private_hosts=frozenset())

    assert 'X-Weave-Ingest-Signature' not in captured['headers']


def test_send_webhook_request_transport_failure_returns_zero_status() -> None:
    from app.services.safe_fetch import SafeFetchError

    with patch('app.services.webhooks.safe_fetch', side_effect=SafeFetchError('blocked: private address')):
        http_status, error_message = send_webhook_request(
            'https://example.com/hook', {'event': 'job.finished'}, None, allowed_private_hosts=frozenset()
        )
    assert http_status == 0
    assert 'blocked' in error_message


def test_send_webhook_request_4xx_returns_status_only() -> None:
    # The receiver's body never reaches the user: it may be an
    # internal service's error page.
    class _FakeResponse:
        status_code = 422
        body = b'bad payload'

    with patch('app.services.webhooks.safe_fetch', return_value=_FakeResponse()):
        http_status, error_message = send_webhook_request(
            'https://example.com/hook', {'event': 'job.finished'}, None, allowed_private_hosts=frozenset()
        )
    assert http_status == 422
    assert error_message == 'HTTP 422'


# --- Payload builders ---------------------------------------------------------

def test_build_job_payload_shape_finished_includes_markdown() -> None:
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_payload_user', email='webhook_payload_user@example.com')
        job = _make_job(db, user.id, markdown='# hi')
        payload = build_job_payload(db, job, 'job.finished', include_markdown=True)

        assert payload['event'] == 'job.finished'
        assert payload['markdown'] == '# hi'
        assert payload['error_message'] is None
        assert payload['job']['id'] == job.id
        assert payload['job']['filename'] == 'report.pdf'
        assert payload['job']['status'] == 'FINISHED'
        assert payload['job']['folder'] == 'inbox'
        assert payload['job']['subfolder'] == 'q3'
        assert payload['job']['profile_id'] == 'ppocrv6_small'
        assert payload['job']['document_version'] == 1
        assert payload['job']['content_sha256'] == job.content_sha256
        assert payload['download_url'].endswith(f'/api/v1/jobs/{job.id}/download')
        datetime.fromisoformat(payload['timestamp'])  # parses without raising
    finally:
        db.close()


def test_build_job_payload_failed_has_null_markdown_and_error_message() -> None:
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_payload_user2', email='webhook_payload_user2@example.com')
        job = _make_job(db, user.id, status=JobStatus.FAILED, error_message='OCR timed out')
        payload = build_job_payload(db, job, 'job.failed', include_markdown=False)

        assert payload['markdown'] is None
        assert payload['error_message'] == 'OCR timed out'
        assert payload['job']['status'] == 'FAILED'
    finally:
        db.close()


def test_build_run_payload_shape() -> None:
    run = ImportRun(
        source_id=None,
        owner_id=None,
        kind='confluence',
        scope_type='space',
        scope_value='ENG',
        options={},
        state={'frontier': [], 'visited': {}, 'errors': []},
        pages_imported=7,
        pages_failed=2,
    )
    run.id = 'run-1'
    payload = build_run_payload(run)
    assert payload == {
        'event': 'import_run.finished',
        'timestamp': payload['timestamp'],
        'run': {
            'id': 'run-1',
            'scope_type': 'space',
            'scope_value': 'ENG',
            'pages_imported': 7,
            'pages_failed': 2,
        },
    }
    datetime.fromisoformat(payload['timestamp'])


# --- build_document_processed_payload -----------------------------------------

def test_build_document_processed_payload_shape() -> None:
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_docproc_user', email='webhook_docproc_user@example.com')
        job_id = 'job-doc-proc-1'
        frontmatter_data = {
            'source': f'{job_id}.pdf',
            'original_filename': 'report.pdf',
            'pages': 3,
            'profile': 'Standard OCR',
            'profile_id': 'ppocrv6_small',
            'mode': 'single',
            'job_id': job_id,
            'document_version': 1,
            'content_sha256': 'a' * 64,
            'processed_at': '2026-08-31T14:23:45Z',
            'engine': 'paddleocr',
        }
        job = Job(
            id=job_id,
            original_filename='report.pdf',
            upload_path=f'/tmp/{job_id}.pdf',
            status=JobStatus.FINISHED,
            result_markdown=_frontmatter_markdown(frontmatter_data),
            owner_id=user.id,
            document_version=1,
            content_sha256='a' * 64,
            processing_info={
                'settings': {'profile_id': 'ppocrv6_small', 'mode': 'single'},
                'execution': {
                    'status': 'finished',
                    'engine': 'paddleocr',
                    'finished_at': '2026-08-31T14:23:45.500000+00:00',
                    'quality_gate': _quality_gate(),
                },
            },
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        payload = build_document_processed_payload(job)

        assert payload['event'] == 'document.processed'
        assert payload['job_id'] == job_id
        assert payload['document_version'] == 1
        assert payload['previous_job_id'] is None
        assert payload['content_sha256'] == 'a' * 64
        assert payload['original_filename'] == 'report.pdf'
        assert payload['markdown_url'].endswith(f'/api/v1/jobs/{job_id}/download')
        assert payload['frontmatter']['source'] == frontmatter_data['source']
        assert payload['frontmatter']['pages'] == 3
        assert payload['quality'] == {
            'grade': 'A',
            'recommendation': 'allow',
            'signals': _quality_gate()['signals'],
        }
        assert payload['engine'] == 'paddleocr'
        # engine/processed_at come from the parsed frontmatter, not a
        # separately-derived value -- guarantees they match what a consumer
        # sees when it actually fetches markdown_url.
        assert payload['processed_at'] == '2026-08-31T14:23:45Z'
        datetime.fromisoformat(payload['timestamp'])  # parses without raising
    finally:
        db.close()


def test_build_document_processed_payload_carries_version_lineage() -> None:
    """document_version/previous_job_id come straight off the Job row, and
    quality.grade/recommendation are the quality_gate's own values verbatim
    (not re-derived) -- exercised here with a non-default grade/recommendation
    pair and a real reprocessing lineage."""
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_docproc_user2', email='webhook_docproc_user2@example.com')
        # previous_job_id is a real FK to jobs.id -- the predecessor row must
        # exist first.
        predecessor = Job(
            id='job-v1', original_filename='report-v1.pdf', upload_path='/tmp/report-v1.pdf',
            status=JobStatus.FINISHED, owner_id=user.id, content_sha256='b' * 64,
        )
        db.add(predecessor)
        db.commit()
        job = Job(
            id='job-v2',
            original_filename='report-v2.pdf',
            upload_path='/tmp/report-v2.pdf',
            status=JobStatus.FINISHED,
            result_markdown=_frontmatter_markdown({'engine': 'pypdf-fallback', 'processed_at': '2026-08-31T00:00:00Z'}),
            owner_id=user.id,
            document_version=2,
            previous_job_id='job-v1',
            content_sha256='b' * 64,
            processing_info={
                'execution': {'engine': 'pypdf-fallback', 'quality_gate': _quality_gate(grade='B', recommendation='warn')},
            },
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        payload = build_document_processed_payload(job)
        assert payload['document_version'] == 2
        assert payload['previous_job_id'] == 'job-v1'
        assert payload['quality']['grade'] == 'B'
        assert payload['quality']['recommendation'] == 'warn'
        assert payload['engine'] == 'pypdf-fallback'
    finally:
        db.close()


@pytest.mark.parametrize('value', ['2026-06-31', '!!timestamp foo', '!!int ""', '!!bool foo'])
def test_frontmatter_with_an_unreadable_value_is_ignored(value) -> None:
    assert webhooks._parse_frontmatter(f'---\nvalid_until: {value}\n---\n\nText') == {}


def test_build_document_processed_payload_falls_back_without_frontmatter() -> None:
    """A result with no recognizable frontmatter block (malformed/legacy)
    must never crash payload building -- frontmatter degrades to {}, and
    engine/processed_at fall back to job.processing_info['execution']."""
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_docproc_user3', email='webhook_docproc_user3@example.com')
        job = Job(
            id='job-no-fm',
            original_filename='weird.eml',
            upload_path='/tmp/weird.eml',
            status=JobStatus.FINISHED,
            result_markdown='no frontmatter at all, just body text',
            owner_id=user.id,
            document_version=1,
            content_sha256='c' * 64,
            processing_info={
                'execution': {
                    'engine': 'mail-eml',
                    'finished_at': '2026-08-31T10:00:00+00:00',
                    'quality_gate': _quality_gate(grade='C', recommendation='block'),
                },
            },
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        payload = build_document_processed_payload(job)
        assert payload['frontmatter'] == {}
        assert payload['engine'] == 'mail-eml'
        assert payload['processed_at'] == '2026-08-31T10:00:00+00:00'
        assert payload['quality']['grade'] == 'C'
        assert payload['quality']['recommendation'] == 'block'
    finally:
        db.close()


def test_build_document_processed_payload_missing_quality_gate_defaults_gracefully() -> None:
    """Defensive: an execution dict with no quality_gate at all (e.g. a test
    double, or a future code path) must not raise -- quality degrades to
    None/None/{} rather than crashing the whole dispatch hook."""
    db = TestingSessionLocal()
    try:
        user = create_test_user(username='webhook_docproc_user4', email='webhook_docproc_user4@example.com')
        job = Job(
            id='job-no-quality',
            original_filename='plain.pdf',
            upload_path='/tmp/plain.pdf',
            status=JobStatus.FINISHED,
            result_markdown=_frontmatter_markdown({'engine': 'paddleocr'}),
            owner_id=user.id,
            document_version=1,
            content_sha256='d' * 64,
            processing_info={'execution': {'engine': 'paddleocr'}},
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        payload = build_document_processed_payload(job)
        assert payload['quality'] == {'grade': None, 'recommendation': None, 'signals': {}}
    finally:
        db.close()


# --- deliver_webhook worker task ---------------------------------------------

def test_deliver_webhook_happy_path_marks_sent(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user', email='webhook_task_user@example.com')
    connection = _make_connection(db, user.id, secret='sekret')
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id

    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)) as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_called_once()
    args = mock_send.call_args[0]
    assert args[0] == connection.url
    assert args[1]['event'] == 'job.finished'
    assert args[1]['markdown'] == job.result_markdown  # job.finished -> include_markdown=True
    assert args[2] == 'sekret'

    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'sent'
    assert refreshed.http_status == 200
    assert refreshed.error_message is None
    assert refreshed.attempts == 1
    assert (refreshed.lease_token, refreshed.lease_until, refreshed.next_attempt_at) == (None, None, None)


def test_deliver_webhook_import_run_payload(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user_run', email='webhook_task_user_run@example.com')
    connection = _make_connection(db, user.id, events=('import_run.finished',))
    run = ImportRun(
        owner_id=user.id, kind='confluence', scope_type='space', scope_value='ENG',
        options={}, state={'frontier': [], 'visited': {}, 'errors': []},
        pages_imported=3, pages_failed=1,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    delivery = _make_delivery(db, connection, import_run_id=run.id, event='import_run.finished')
    delivery_id = delivery.id

    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)) as mock_send:
        deliver_webhook(delivery_id)

    payload = mock_send.call_args[0][1]
    assert payload['event'] == 'import_run.finished'
    assert payload['run']['id'] == run.id
    assert payload['run']['pages_imported'] == 3

    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'sent'



def test_historical_collection_delivery_is_failed_without_network_call(db_session) -> None:
    user = create_test_user(
        username='webhook_legacy_collection',
        email='webhook_legacy_collection@example.com',
    )
    connection = _make_connection(db_session, user.id)
    collection = add_legacy_collection(
        db_session,
        id=str(uuid.uuid4()),
        slug='legacy-collection',
        name='Legacy collection',
        owner_id=user.id,
    )
    db_session.commit()
    delivery = _make_delivery(
        db_session,
        connection,
        collection_id=collection.id,
        event='collection.updated',
    )

    with patch.object(webhook_tasks, 'send_webhook_request') as send:
        deliver_webhook.run(delivery.id)

    send.assert_not_called()
    db_session.expire_all()
    stored = db_session.get(WebhookDelivery, delivery.id)
    assert stored.status == 'failed'
    assert stored.error_message == 'generic collection registry exports are retired'

def test_deliver_webhook_document_processed_uses_document_payload(db_session) -> None:
    """deliver_webhook must branch on delivery.event: 'document.processed'
    gets build_document_processed_payload (markdown_url, frontmatter,
    quality), never build_job_payload's inline 'markdown' field."""
    db = db_session
    user = create_test_user(username='webhook_task_docproc', email='webhook_task_docproc@example.com')
    connection = _make_connection(db, user.id, events=('document.processed',), secret='sekret')
    job = Job(
        original_filename='report.pdf',
        upload_path='/tmp/report.pdf',
        status=JobStatus.FINISHED,
        result_markdown=_frontmatter_markdown({'engine': 'paddleocr', 'processed_at': '2026-08-31T09:00:00Z'}),
        owner_id=user.id,
        document_version=1,
        content_sha256='e' * 64,
        processing_info={'execution': {'engine': 'paddleocr', 'quality_gate': _quality_gate()}},
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    delivery = _make_delivery(db, connection, job_id=job.id, event='document.processed')
    delivery_id = delivery.id

    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)) as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_called_once()
    args = mock_send.call_args[0]
    assert args[0] == connection.url
    payload = args[1]
    assert payload['event'] == 'document.processed'
    assert 'markdown' not in payload  # unlike job.finished -- markdown_url instead of inline markdown
    assert payload['markdown_url'].endswith(f'/api/v1/jobs/{job.id}/download')
    assert payload['quality']['grade'] == 'A'
    assert payload['quality']['recommendation'] == 'allow'
    assert args[2] == 'sekret'

    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'sent'
    assert refreshed.http_status == 200


def test_deliver_webhook_document_processed_signs_body_like_every_other_event(db_session) -> None:
    """End-to-end through the real send_webhook_request (only safe_fetch
    mocked): document.processed gets the exact same X-Weave-Ingest-Event /
    X-Weave-Ingest-Signature headers, computed over the real serialized
    document.processed payload."""
    db = db_session
    user = create_test_user(username='webhook_task_docproc_sig', email='webhook_task_docproc_sig@example.com')
    connection = _make_connection(db, user.id, events=('document.processed',), secret='top-secret')
    job = Job(
        original_filename='signed.pdf',
        upload_path='/tmp/signed.pdf',
        status=JobStatus.FINISHED,
        result_markdown=_frontmatter_markdown({'engine': 'paddleocr', 'processed_at': '2026-08-31T09:00:00Z'}),
        owner_id=user.id,
        document_version=1,
        content_sha256='f' * 64,
        processing_info={'execution': {'engine': 'paddleocr', 'quality_gate': _quality_gate()}},
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    delivery = _make_delivery(db, connection, job_id=job.id, event='document.processed')
    delivery_id = delivery.id

    captured = {}

    class _FakeResponse:
        status_code = 200
        body = b'{}'

    def _fake_safe_fetch(url, *, method, headers, body, timeout, total_timeout, max_bytes, allowed_private_hosts):
        captured['headers'] = headers
        captured['body'] = body
        return _FakeResponse()

    with patch('app.services.webhooks.safe_fetch', side_effect=_fake_safe_fetch):
        deliver_webhook(delivery_id)

    assert captured['headers']['X-Weave-Ingest-Event'] == 'document.processed'
    expected_hex = hmac.new(b'top-secret', captured['body'], hashlib.sha256).hexdigest()
    assert captured['headers']['X-Weave-Ingest-Signature'] == f'sha256={expected_hex}'
    sent_body = json.loads(captured['body'])
    assert sent_body['event'] == 'document.processed'
    assert sent_body['job_id'] == job.id
    assert sent_body['quality']['grade'] == 'A'

    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'sent'


def test_deliver_webhook_4xx_is_final_no_retry_enqueued(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user3', email='webhook_task_user3@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id

    with (
        patch('app.workers.webhook_tasks.send_webhook_request', return_value=(422, 'bad payload')),
        patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task,
    ):
        deliver_webhook(delivery_id)

    mock_send_task.assert_not_called()
    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'failed'
    assert refreshed.http_status == 422
    assert refreshed.error_message == 'bad payload'
    assert refreshed.attempts == 1


def test_deliver_webhook_5xx_stays_pending_and_reenqueues_with_backoff(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user4', email='webhook_task_user4@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id

    with (
        patch('app.workers.webhook_tasks.send_webhook_request', return_value=(503, 'Service Unavailable')),
        patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task,
    ):
        deliver_webhook(delivery_id)

    mock_send_task.assert_called_once()
    args, kwargs = mock_send_task.call_args
    assert args[0] == webhook_tasks.DELIVER_TASK_NAME
    assert kwargs['args'] == [delivery_id]
    assert kwargs['countdown'] == webhook_tasks._BACKOFF_SECONDS[0]

    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'pending'  # not terminal yet
    assert refreshed.http_status == 503
    assert refreshed.attempts == 1
    # The lease is given back, and the row records when the retry is due so
    # the reconciler can tell a lost retry message from one still waiting.
    assert refreshed.lease_token is None and refreshed.lease_until is None
    due = _aware(refreshed.next_attempt_at) - datetime.now(timezone.utc)
    assert timedelta(seconds=webhook_tasks._BACKOFF_SECONDS[0] - 5) < due <= timedelta(seconds=webhook_tasks._BACKOFF_SECONDS[0])


def test_deliver_webhook_exhausts_retries_then_fails(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user5', email='webhook_task_user5@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery.attempts = webhook_tasks._MAX_ATTEMPTS - 1  # this call is the last allowed attempt
    db.commit()
    delivery_id = delivery.id

    with (
        patch('app.workers.webhook_tasks.send_webhook_request', return_value=(0, 'connection refused')),
        patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task,
    ):
        deliver_webhook(delivery_id)

    mock_send_task.assert_not_called()
    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'failed'
    assert refreshed.attempts == webhook_tasks._MAX_ATTEMPTS


def test_deliver_webhook_connection_deleted_marks_failed(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user6', email='webhook_task_user6@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id

    db.delete(connection)
    db.commit()

    with patch('app.workers.webhook_tasks.send_webhook_request') as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_not_called()
    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'failed'
    assert 'deleted' in refreshed.error_message


def test_deliver_webhook_disabled_connection_marks_failed(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user7', email='webhook_task_user7@example.com')
    connection = _make_connection(db, user.id, enabled=False)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id

    with patch('app.workers.webhook_tasks.send_webhook_request') as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_not_called()
    db.expire_all()
    refreshed = db.get(WebhookDelivery, delivery_id)
    assert refreshed.status == 'failed'
    assert 'disabled' in refreshed.error_message


def test_deliver_webhook_non_pending_is_a_noop(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_user8', email='webhook_task_user8@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery.status = 'sent'
    db.commit()
    delivery_id = delivery.id

    with patch('app.workers.webhook_tasks.send_webhook_request') as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_not_called()


# --- Lease and reconciler -------------------------------------------
#
# A delivery whose queue message is lost (failed enqueue, a broker that drops
# messages, a worker killed mid-send) used to stay 'pending' for good. Now
# deliver_webhook claims the row with a lease, and the publication tick's
# housekeeping re-sends a pending row once per grace window and expires rows
# older than webhook_pending_max_age_seconds.

def _aware(value: datetime | None) -> datetime | None:
    # sqlite hands DateTime(timezone=True) back naive.
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _age_delivery(db, delivery: WebhookDelivery, *, seconds: float, next_attempt_in: float | None = None) -> str:
    now = datetime.now(timezone.utc)
    delivery.created_at = now - timedelta(seconds=seconds)
    delivery.updated_at = now - timedelta(seconds=seconds)
    delivery.next_attempt_at = None if next_attempt_in is None else now + timedelta(seconds=next_attempt_in)
    db.commit()
    return delivery.id


@pytest.fixture()
def no_foreign_pending(db_session):
    """The sqlite test DB is shared by the whole session: pending rows other
    tests left behind would age into the reconciler's batch (oldest first,
    _RECONCILE_BATCH rows) and could push this test's rows out of it."""
    db_session.execute(
        WebhookDelivery.__table__.update()
        .where(WebhookDelivery.status == 'pending')
        .values(status='failed', error_message='closed by test isolation')
    )
    db_session.commit()
    return db_session


def _pending_delivery(db, username: str) -> WebhookDelivery:
    user = create_test_user(username=username, email=f'{username}@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    return _make_delivery(db, connection, job_id=job.id, event='job.finished')


def _reconcile() -> tuple[dict, list]:
    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        result = webhook_tasks.reconcile_pending_webhooks()
    return result, [call.kwargs['args'] for call in mock_send_task.call_args_list]


def _resent_ids(enqueued: list) -> list[str]:
    return [args[0] for args in enqueued]


def test_reconciler_reenqueues_a_pending_delivery_whose_message_was_lost(no_foreign_pending) -> None:
    db = no_foreign_pending
    lost = _pending_delivery(db, 'webhook_reconcile_lost')
    lost_id = _age_delivery(db, lost, seconds=settings.webhook_reconcile_grace_seconds + 30)
    fresh_id = _pending_delivery(db, 'webhook_reconcile_fresh').id  # its message may still be on the way
    updated_before = _aware(db.get(WebhookDelivery, lost_id).updated_at)

    result, enqueued = _reconcile()

    assert fresh_id not in _resent_ids(enqueued)
    assert _resent_ids(enqueued) == [lost_id]
    assert result == {'resent': 1, 'expired': 0}
    db.expire_all()
    row = db.get(WebhookDelivery, lost_id)
    assert row.status == 'pending'
    assert abs((_aware(row.next_attempt_at) - datetime.now(timezone.utc)).total_seconds()) < 5
    # updated_at keeps showing the last real progress: a row the reconciler
    # keeps re-sending without any worker picking it up stays visible to
    # "pending AND updated_at < now - 15 min".
    assert _aware(row.updated_at) == updated_before

    # The re-sent message is delivered like the lost one would have been.
    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)):
        deliver_webhook(lost_id)
    db.expire_all()
    assert db.get(WebhookDelivery, lost_id).status == 'sent'


def test_reconciler_resends_each_row_at_most_once_per_grace_window(no_foreign_pending) -> None:
    db = no_foreign_pending
    delivery = _pending_delivery(db, 'webhook_reconcile_once')
    delivery_id = _age_delivery(db, delivery, seconds=settings.webhook_reconcile_grace_seconds + 30)

    _, first = _reconcile()
    _, second = _reconcile()

    assert _resent_ids(first).count(delivery_id) == 1
    assert delivery_id not in _resent_ids(second)

    # Once the grace window after that re-send has passed, it is re-sent again.
    row = db.get(WebhookDelivery, delivery_id)
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=settings.webhook_reconcile_grace_seconds + 1)
    db.commit()
    _, third = _reconcile()
    assert _resent_ids(third).count(delivery_id) == 1


def test_reconciler_waits_for_a_scheduled_retry_plus_grace(no_foreign_pending) -> None:
    db = no_foreign_pending
    delivery = _pending_delivery(db, 'webhook_reconcile_retry_due')
    # Created long ago, but its retry is due in 30 s: the countdown message
    # is still waiting in the broker.
    delivery_id = _age_delivery(db, delivery, seconds=3600, next_attempt_in=30)

    _, enqueued = _reconcile()
    assert delivery_id not in _resent_ids(enqueued)

    row = db.get(WebhookDelivery, delivery_id)
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=settings.webhook_reconcile_grace_seconds + 1)
    db.commit()
    _, enqueued = _reconcile()
    assert delivery_id in _resent_ids(enqueued)


def test_reconciler_skips_a_row_under_a_live_lease(no_foreign_pending) -> None:
    db = no_foreign_pending
    delivery = _pending_delivery(db, 'webhook_reconcile_leased')
    delivery_id = _age_delivery(db, delivery, seconds=settings.webhook_pending_max_age_seconds + 60)
    row = db.get(WebhookDelivery, delivery_id)
    row.lease_token = str(uuid.uuid4())
    row.lease_until = datetime.now(timezone.utc) + timedelta(seconds=60)
    db.commit()

    _, enqueued = _reconcile()

    assert delivery_id not in _resent_ids(enqueued)
    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'pending'  # not expired while a worker holds it


def test_reconciler_expires_ancient_pending_rows(no_foreign_pending) -> None:
    db = no_foreign_pending
    ancient = _pending_delivery(db, 'webhook_reconcile_ancient')
    ancient_id = _age_delivery(db, ancient, seconds=settings.webhook_pending_max_age_seconds + 60)
    sent = _pending_delivery(db, 'webhook_reconcile_ancient_sent')
    sent_id = _age_delivery(db, sent, seconds=settings.webhook_pending_max_age_seconds + 60)
    row = db.get(WebhookDelivery, sent_id)
    row.status = 'sent'
    db.commit()

    result, enqueued = _reconcile()

    assert enqueued == []
    assert result == {'resent': 0, 'expired': 1}
    db.expire_all()
    expired = db.get(WebhookDelivery, ancient_id)
    assert expired.status == 'failed'
    assert expired.error_message == 'expired: queue message lost'
    assert abs((_aware(expired.updated_at) - datetime.now(timezone.utc)).total_seconds()) < 5
    assert db.get(WebhookDelivery, sent_id).status == 'sent'


def test_reconciler_survives_a_broker_outage(no_foreign_pending) -> None:
    db = no_foreign_pending
    delivery = _pending_delivery(db, 'webhook_reconcile_broker_down')
    delivery_id = _age_delivery(db, delivery, seconds=settings.webhook_reconcile_grace_seconds + 30)

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        webhook_tasks.reconcile_pending_webhooks()  # must not raise

    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'pending'


def test_reconciler_is_off_with_the_webhook_kill_switch(db_session, monkeypatch) -> None:
    db = db_session
    delivery = _pending_delivery(db, 'webhook_reconcile_disabled')
    delivery_id = _age_delivery(db, delivery, seconds=settings.webhook_pending_max_age_seconds + 60)
    monkeypatch.setattr(settings, 'webhooks_enabled', False)

    result, enqueued = _reconcile()

    assert enqueued == [] and result == {'resent': 0, 'expired': 0}
    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'pending'


def test_deliver_webhook_duplicate_message_is_a_noop_while_leased(db_session) -> None:
    db = db_session
    delivery = _pending_delivery(db, 'webhook_lease_duplicate')
    delivery_id = delivery.id
    other_token = str(uuid.uuid4())
    delivery.lease_token = other_token
    delivery.lease_until = datetime.now(timezone.utc) + timedelta(seconds=60)
    db.commit()

    with patch('app.workers.webhook_tasks.send_webhook_request') as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_not_called()
    db.expire_all()
    row = db.get(WebhookDelivery, delivery_id)
    assert (row.status, row.attempts, row.lease_token) == ('pending', 0, other_token)


def test_deliver_webhook_reclaims_after_expired_lease(db_session) -> None:
    db = db_session
    delivery = _pending_delivery(db, 'webhook_lease_expired')
    delivery_id = delivery.id
    # A worker was killed mid-send: its lease ran out without a result.
    delivery.lease_token = str(uuid.uuid4())
    delivery.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()

    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)) as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_called_once()
    db.expire_all()
    row = db.get(WebhookDelivery, delivery_id)
    assert (row.status, row.attempts, row.lease_token, row.lease_until) == ('sent', 1, None, None)


def test_deliver_webhook_ignores_a_not_yet_due_retry_time(db_session) -> None:
    """No next_attempt_at gate in the claim: a message that arrives is
    worth processing (a countdown that fires a little early, or the
    reconciler's re-send); duplicates are bounded by the lease and by
    _MAX_ATTEMPTS."""
    db = db_session
    delivery = _pending_delivery(db, 'webhook_lease_early')
    delivery_id = _age_delivery(db, delivery, seconds=60, next_attempt_in=30)

    with patch('app.workers.webhook_tasks.send_webhook_request', return_value=(200, None)) as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_called_once()


def test_deliver_webhook_result_never_overwrites_a_row_someone_else_reclaimed(db_session) -> None:
    db = db_session
    delivery = _pending_delivery(db, 'webhook_lease_stolen')
    delivery_id = delivery.id
    thief = str(uuid.uuid4())

    def _slow_send(*args, **kwargs):
        # While this worker was stuck in the HTTP call its lease ran out and
        # another worker claimed the row.
        with TestingSessionLocal() as other:
            row = other.get(WebhookDelivery, delivery_id)
            row.lease_token = thief
            row.lease_until = datetime.now(timezone.utc) + timedelta(seconds=60)
            other.commit()
        return 200, None

    with patch('app.workers.webhook_tasks.send_webhook_request', side_effect=_slow_send):
        deliver_webhook(delivery_id)

    db.expire_all()
    row = db.get(WebhookDelivery, delivery_id)
    assert (row.status, row.lease_token, row.attempts) == ('pending', thief, 0)


def test_deliver_webhook_retry_enqueue_failure_leaves_the_row_to_the_reconciler(db_session, caplog) -> None:
    db = db_session
    delivery = _pending_delivery(db, 'webhook_retry_broker_down')
    delivery_id = delivery.id

    with (
        caplog.at_level('WARNING', logger='app.workers.webhook_tasks'),
        patch('app.workers.webhook_tasks.send_webhook_request', return_value=(503, 'Service Unavailable')),
        patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')),
    ):
        deliver_webhook(delivery_id)  # must not raise or mark the row failed

    db.expire_all()
    row = db.get(WebhookDelivery, delivery_id)
    assert (row.status, row.attempts, row.lease_token) == ('pending', 1, None)
    assert row.next_attempt_at is not None
    messages = [record.getMessage() for record in caplog.records]
    # Handled where it happens, not by the task's defensive catch-all.
    assert any('could not schedule the retry' in message for message in messages)
    assert not any(message.startswith(f'webhook delivery {delivery_id} failed') for message in messages)


def test_deliver_webhook_without_any_subject_fails_with_its_own_reason(db_session) -> None:
    """The state a pending row is left in when its job is deleted
    (job_id is ON DELETE SET NULL) -- the reconciler re-sends such rows."""
    db = db_session
    user = create_test_user(username='webhook_no_subject', email='webhook_no_subject@example.com')
    connection = _make_connection(db, user.id)
    delivery_id = _make_delivery(db, connection).id

    with patch('app.workers.webhook_tasks.send_webhook_request') as mock_send:
        deliver_webhook(delivery_id)

    mock_send.assert_not_called()
    db.expire_all()
    row = db.get(WebhookDelivery, delivery_id)
    assert row.status == 'failed'
    assert row.error_message == 'delivery has neither a job, an import run, nor a collection to build a payload from'
    assert (row.lease_token, row.lease_until) == (None, None)


def test_reconciler_never_touches_a_leased_or_terminal_row_inside_the_window(no_foreign_pending) -> None:
    db = no_foreign_pending
    window = settings.webhook_reconcile_grace_seconds + 30
    leased = _pending_delivery(db, 'webhook_reconcile_window_leased')
    leased_id = _age_delivery(db, leased, seconds=window)
    leased.lease_token = str(uuid.uuid4())
    leased.lease_until = datetime.now(timezone.utc) + timedelta(seconds=60)
    terminal_ids = []
    for status in ('sent', 'failed'):
        row = _pending_delivery(db, f'webhook_reconcile_window_{status}')
        terminal_ids.append(_age_delivery(db, row, seconds=window))
        row.status = status
    lost_id = _age_delivery(db, _pending_delivery(db, 'webhook_reconcile_window_lost'), seconds=window)
    db.commit()

    result, enqueued = _reconcile()

    assert _resent_ids(enqueued) == [lost_id]
    assert result == {'resent': 1, 'expired': 0}
    db.expire_all()
    for delivery_id in (leased_id, *terminal_ids):
        assert db.get(WebhookDelivery, delivery_id).next_attempt_at is None


def test_reconciler_lets_a_row_retrying_across_the_upgrade_finish_its_backoff(no_foreign_pending) -> None:
    """Rows mid-retry when 0077 is deployed have attempts but no due time,
    and their countdown message may still be on its way."""
    db = no_foreign_pending
    grace = settings.webhook_reconcile_grace_seconds
    longest_backoff = webhook_tasks._BACKOFF_SECONDS[-1]
    now = datetime.now(timezone.utc)
    waiting = _pending_delivery(db, 'webhook_reconcile_upgrade_waiting')
    lost = _pending_delivery(db, 'webhook_reconcile_upgrade_lost')
    for row, last_attempt_ago in ((waiting, grace + 30), (lost, grace + longest_backoff + 30)):
        row.created_at = now - timedelta(seconds=3600)
        row.updated_at = now - timedelta(seconds=last_attempt_ago)
        row.attempts = 3
    db.commit()

    _, enqueued = _reconcile()

    assert _resent_ids(enqueued) == [lost.id]


def test_failed_dispatch_insert_leaves_the_callers_session_usable(db_session, monkeypatch) -> None:
    """A new worker can run before the backend migrated: the INSERT fails.
    The job/run completion that called the dispatcher catches the error and
    must still be able to use its session for its remaining steps."""
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    db = db_session
    user = create_test_user(username='webhook_dispatch_rollback', email='webhook_dispatch_rollback@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id, webhook_connection_id=connection.id)
    real_add = db.add

    def _broken_add(instance, *args, **kwargs):
        if isinstance(instance, WebhookDelivery):
            instance.connection_name = None  # NOT NULL: the INSERT fails at the database
        real_add(instance, *args, **kwargs)

    monkeypatch.setattr(db, 'add', _broken_add)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task, pytest.raises(IntegrityError):
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()
    assert db.scalar(select(Job.id).where(Job.id == job.id)) == job.id


# --- Job-completion dispatch hook (app/workers/tasks.py) --------------------
#
# Regression coverage for the opt-in rewrite: a delivery now only ever
# happens when the job/run itself carries a webhook_connection_id, never
# just because the owner happens to have a matching subscribed connection.

def test_dispatch_job_event_noop_without_configured_connection(db_session) -> None:
    """Regression (the opt-in core): owner has an enabled connection
    subscribed to job.finished, but the job itself was never configured
    with a webhook_connection_id -- must be a complete no-op."""
    db = db_session
    user = create_test_user(username='webhook_hook_user', email='webhook_hook_user@example.com')
    _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id)  # no webhook_connection_id in settings

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0


def test_dispatch_job_event_delivers_only_to_configured_connection(db_session) -> None:
    """Regression: the job is configured with one connection; a second
    enabled connection also subscribed to job.finished exists for the same
    owner but was never selected on the job -- exactly one delivery, for
    the configured connection, must be created."""
    db = db_session
    user = create_test_user(username='webhook_hook_user2', email='webhook_hook_user2@example.com')
    configured = _make_connection(db, user.id, events=('job.finished',))
    _make_connection(db, user.id, events=('job.finished',))  # second subscribed connection, not configured
    job = _make_job(db, user.id, webhook_connection_id=configured.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_called_once()
    db.expire_all()
    deliveries = db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).all()
    assert len(deliveries) == 1
    assert deliveries[0].connection_id == configured.id
    assert deliveries[0].event == 'job.finished'
    assert deliveries[0].status == 'pending'


def test_dispatch_job_event_never_leaves_a_chat_only_space(db_session) -> None:
    """"Nur im Chat": a webhook always goes to an outside system, so a job in
    such a space creates no delivery -- even with a configured connection
    and an owner who is the space's owner. The same check also guards the
    send step (_recipient_allowed) and the review-due fan-out."""
    db = db_session
    user = create_test_user(username='webhook_chat_only', email='webhook_chat_only@example.com')
    connection = _make_connection(db, user.id, events=('job.finished', 'document.review_due'))
    space = add_legacy_collection(db, owner_id=user.id, slug='intern-webhook', name='Intern', chat_only=True)
    job = _make_job(db, user.id, webhook_connection_id=connection.id)
    job.processing_info = {'settings': {**job.processing_info['settings'], 'collection_id': space.id}}
    db.commit()

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')
        assert webhook_tasks.dispatch_review_due_event(db, job, space) == 0

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.owner_id == user.id).count() == 0
    assert webhook_tasks._recipient_allowed(db, user.id, job) is False

    space.chat_only = False
    db.commit()
    assert webhook_tasks._recipient_allowed(db, user.id, job) is True


def test_profile_comparison_variant_follows_the_space_of_its_document(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_variant', email='webhook_variant@example.com')
    connection = _make_connection(db, user.id)
    space = add_legacy_collection(db, owner_id=user.id, slug='intern-variant', name='Intern', chat_only=True)
    source = _make_job(db, user.id)
    source.processing_info = {'settings': {'collection_id': space.id}}
    run = BenchmarkRun(owner_id=user.id, original_filename='x.pdf', content_sha256='0' * 64, source_job_id=source.id)
    db.add(run)
    db.flush()
    variant = _make_job(db, user.id)
    variant.benchmark_run_id = run.id
    delivery = WebhookDelivery(
        connection_id=connection.id, connection_name=connection.name, owner_id=user.id, event='job.finished',
        job_id=variant.id, status='pending',
    )
    db.add(delivery)
    db.commit()

    with patch.object(webhook_tasks, 'send_webhook_request') as send:
        webhook_tasks.deliver_webhook.run(delivery.id)
    send.assert_not_called()
    db.expire_all()
    assert db.get(WebhookDelivery, delivery.id).status == 'failed'

    space.chat_only = False
    db.commit()
    assert webhook_tasks._recipient_allowed(db, user.id, variant) is True
    db.execute(delete(CollectionGrant).where(CollectionGrant.collection_id == space.id))
    db.commit()
    db.expire_all()
    assert webhook_tasks._recipient_allowed(db, user.id, variant) is False
    run.source_job_id = str(uuid.uuid4())
    db.commit()
    assert webhook_tasks._recipient_allowed(db, user.id, variant) is False


def test_dispatch_job_event_document_processed_delivers_when_configured(db_session) -> None:
    """document.processed is dispatched through the exact same
    dispatch_job_event call as job.finished/job.failed (just a different
    event string) -- a connection subscribed to both receives two separate
    deliveries for one job completion."""
    db = db_session
    user = create_test_user(username='webhook_hook_docproc', email='webhook_hook_docproc@example.com')
    configured = _make_connection(db, user.id, events=('job.finished', 'document.processed'))
    job = _make_job(db, user.id, webhook_connection_id=configured.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')
        webhook_tasks.dispatch_job_event(db, job, 'document.processed')

    assert mock_send_task.call_count == 2
    db.expire_all()
    events = sorted(d.event for d in db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).all())
    assert events == ['document.processed', 'job.finished']


def test_dispatch_job_event_document_processed_noop_when_not_subscribed(db_session) -> None:
    """A connection subscribed only to job.finished must not also pick up
    document.processed just because both are dispatched for the same job."""
    db = db_session
    user = create_test_user(username='webhook_hook_docproc2', email='webhook_hook_docproc2@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')
        webhook_tasks.dispatch_job_event(db, job, 'document.processed')

    mock_send_task.assert_called_once()  # job.finished only
    db.expire_all()
    deliveries = db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).all()
    assert len(deliveries) == 1
    assert deliveries[0].event == 'job.finished'


def test_dispatch_document_processed_noop_for_benchmark_job(db_session) -> None:
    """Benchmark variant jobs (app/api/portal_benchmark.py's start_portal_benchmark) never
    stamp a webhook_connection_id into settings -- the exact same exclusion
    job.finished already relies on (see
    test_dispatch_job_event_noop_without_configured_connection above) -- so a
    benchmark job must never produce a document.processed delivery either,
    even when the owner has a connection subscribed to it."""
    db = db_session
    user = create_test_user(username='webhook_benchmark_user', email='webhook_benchmark_user@example.com')
    _make_connection(db, user.id, events=('job.finished', 'document.processed'))
    job = _make_job(db, user.id)  # no webhook_connection_id -- mirrors a benchmark variant job
    job.processing_info = {
        'settings': {'mode': 'benchmark', 'benchmark_run_id': 'run-1', 'variant_kind': 'ocr'},
    }
    db.commit()

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')
        webhook_tasks.dispatch_job_event(db, job, 'document.processed')

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0


def test_dispatch_job_event_configured_connection_not_subscribed_is_noop(db_session) -> None:
    """Regression: the configured connection exists, is enabled, and is
    owned by the job's owner, but its events list doesn't include this
    event -- still zero deliveries."""
    db = db_session
    user = create_test_user(username='webhook_hook_user3', email='webhook_hook_user3@example.com')
    connection = _make_connection(db, user.id, events=('job.failed',))  # not subscribed to job.finished
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0


def test_dispatch_job_event_configured_connection_disabled_is_noop(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_hook_user_disabled_conn', email='webhook_hook_user_disabled_conn@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',), enabled=False)
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0


def test_dispatch_job_event_configured_connection_owned_by_other_user_is_noop(db_session) -> None:
    """Regression: the connection id stored on the job belongs to a
    different owner (stale/foreign id) -- must not be usable."""
    db = db_session
    owner = create_test_user(username='webhook_hook_owner', email='webhook_hook_owner@example.com')
    other = create_test_user(username='webhook_hook_other', email='webhook_hook_other@example.com')
    foreign_connection = _make_connection(db, other.id, events=('job.finished',))
    job = _make_job(db, owner.id, webhook_connection_id=foreign_connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0


def test_webhooks_stop_once_the_uploader_loses_the_space_or_is_deactivated(db_session) -> None:
    """ADR 0008: a lost grant and a deactivation take effect immediately --
    a restart by another member must not push the document to the former
    uploader's endpoint, neither at dispatch nor at delivery time."""
    db = db_session
    uploader = create_test_user(username='webhook_revoked_uploader', email='webhook_revoked_uploader@example.com')
    space_owner = create_test_user(username='webhook_revoked_owner', email='webhook_revoked_owner@example.com')
    connection = _make_connection(db, uploader.id, events=('job.finished',))
    space = add_legacy_collection(
        db, id=str(uuid.uuid4()), slug=f'revoked-{uuid.uuid4().hex[:6]}', name='Revoked', owner_id=space_owner.id,
    )
    db.commit()
    job = _make_job(db, uploader.id, webhook_connection_id=connection.id)
    job.processing_info = {'settings': {**job.processing_info['settings'], 'collection_id': space.id}}
    db.commit()

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')
    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).count() == 0

    # A delivery queued while the uploader still had access is not sent
    # once they are deactivated.
    own_job = _make_job(db, uploader.id, webhook_connection_id=connection.id)
    delivery = _make_delivery(db, connection, job_id=own_job.id)
    db.get(User, uploader.id).is_active = False
    db.commit()
    with patch.object(webhook_tasks, 'send_webhook_request') as send:
        deliver_webhook.run(delivery.id)
    send.assert_not_called()
    db.expire_all()
    assert db.get(WebhookDelivery, delivery.id).status == 'failed'


def test_dispatch_job_event_noop_when_webhooks_disabled(db_session, monkeypatch) -> None:
    db = db_session
    monkeypatch.setattr(webhook_tasks.settings, 'webhooks_enabled', False)
    user = create_test_user(username='webhook_hook_user_wh_disabled', email='webhook_hook_user_wh_disabled@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')

    mock_send_task.assert_not_called()


def test_dispatch_job_event_respects_pending_cap(db_session, monkeypatch) -> None:
    db = db_session
    monkeypatch.setattr(webhook_tasks.settings, 'webhook_max_pending_deliveries_per_user', 0)
    user = create_test_user(username='webhook_hook_user6', email='webhook_hook_user6@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_job_event(db, job, 'job.finished')  # must not raise

    # No silent drop: the skipped event is a visible failed row, never enqueued.
    mock_send_task.assert_not_called()
    db.expire_all()
    deliveries = db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).all()
    assert [(d.event, d.status, d.error_message, d.attempts) for d in deliveries] == [
        ('job.finished', 'failed', webhook_tasks.CAP_REACHED_MESSAGE, 0),
    ]
    assert deliveries[0].connection_id == connection.id


# --- Import-run dispatch hook (app/workers/import_tasks.py) -----------------
#
# Same opt-in contract as dispatch_job_event above, but reading
# webhook_connection_id from run.options instead of processing_info.

def test_dispatch_run_event_delivers_when_configured(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_run_user', email='webhook_run_user@example.com')
    connection = _make_connection(db, user.id, events=('import_run.finished',))
    run = _make_run(db, user.id, webhook_connection_id=connection.id, pages_imported=3)

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_run_event(db, run)

    mock_send_task.assert_called_once()
    db.expire_all()
    deliveries = db.query(WebhookDelivery).filter(WebhookDelivery.import_run_id == run.id).all()
    assert len(deliveries) == 1
    assert deliveries[0].connection_id == connection.id
    assert deliveries[0].event == 'import_run.finished'
    assert deliveries[0].status == 'pending'


def test_dispatch_run_event_noop_without_configured_connection(db_session) -> None:
    """Regression: owner has an enabled connection subscribed to
    import_run.finished, but the run itself has no webhook_connection_id in
    its options -- must be a complete no-op."""
    db = db_session
    user = create_test_user(username='webhook_run_user2', email='webhook_run_user2@example.com')
    _make_connection(db, user.id, events=('import_run.finished',))
    run = _make_run(db, user.id)  # no webhook_connection_id in options

    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.dispatch_run_event(db, run)

    mock_send_task.assert_not_called()
    assert db.query(WebhookDelivery).filter(WebhookDelivery.import_run_id == run.id).count() == 0


def test_process_job_completion_hook_swallows_webhook_dispatch_errors(monkeypatch, tmp_path) -> None:
    """Drives the real app/workers/tasks.process_job task end to end with
    webhook_tasks.dispatch_job_event patched to raise: the job must still
    land FINISHED (the try/except around the hook in tasks.py must swallow
    the error), not FAILED and not propagate the exception out of the task.
    """
    from app.core.config import settings
    from app.workers import tasks

    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *args, **kwargs: ('# hook-test result', {'page_count': 1}),
    )
    monkeypatch.setattr(tasks.webhook_tasks, 'stage_job_event', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    settings.worker_tmp_dir = tmp_path / 'work'

    upload_path = 'inbox/hook-job/hook-job.pdf'

    db = TestingSessionLocal()
    user = create_test_user(username='webhook_hook_user4', email='webhook_hook_user4@example.com')
    db.add(Job(
        id='hook-job',
        original_filename='hook-job.pdf',
        upload_path=str(upload_path),
        upload_object_id=stored_upload(b'%PDF-1.4 fake upload content'),
        status=JobStatus.PENDING,
        owner_id=user.id,
        processing_info={'settings': {'storage_folder': 'inbox'}},
    ))
    db.commit()
    db.close()

    tasks.process_job('hook-job')  # must not raise despite the dispatch hook throwing

    db = TestingSessionLocal()
    job = db.get(Job, 'hook-job')
    assert job.status == JobStatus.FINISHED
    assert job.error_message is None
    db.close()


def test_process_job_completion_dispatches_document_processed_alongside_job_finished(monkeypatch, tmp_path) -> None:
    """End-to-end through the real app/workers/tasks.process_job completion
    hook: a successful run must call dispatch_job_event for BOTH
    'job.finished' and 'document.processed', in that order, as two separate
    calls (never a single fan-out inside dispatch_job_event itself)."""
    from app.core.config import settings
    from app.workers import tasks

    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *args, **kwargs: (
            '# hook-test result',
            {'page_count': 1, 'engine': 'paddleocr', 'quality_gate': _quality_gate()},
        ),
    )
    dispatched_events: list[str] = []
    monkeypatch.setattr(
        tasks.webhook_tasks, 'stage_job_event',
        lambda db, job, event: dispatched_events.append(event) or [],
    )
    settings.worker_tmp_dir = tmp_path / 'work'

    upload_path = 'inbox/both-events-job/both-events-job.pdf'

    db = TestingSessionLocal()
    user = create_test_user(username='webhook_hook_user_both', email='webhook_hook_user_both@example.com')
    db.add(Job(
        id='both-events-job',
        original_filename='both-events-job.pdf',
        upload_path=str(upload_path),
        upload_object_id=stored_upload(b'%PDF-1.4 fake upload content'),
        status=JobStatus.PENDING,
        owner_id=user.id,
        processing_info={'settings': {'storage_folder': 'inbox'}},
    ))
    db.commit()
    db.close()

    tasks.process_job('both-events-job')

    assert dispatched_events == ['job.finished', 'document.processed']


def test_process_job_completion_swallows_document_processed_dispatch_error_only(monkeypatch, tmp_path) -> None:
    """The document.processed dispatch has its own try/except, separate from
    job.finished's: a failure raised only on the document.processed call must
    still land the job FINISHED (job.finished itself already succeeded), not
    FAILED, and not propagate out of the task."""
    from app.core.config import settings
    from app.workers import tasks

    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *args, **kwargs: ('# result', {'page_count': 1}),
    )

    def _dispatch(db, job, event):
        if event == 'document.processed':
            raise RuntimeError('document.processed dispatch boom')
        return []

    monkeypatch.setattr(tasks.webhook_tasks, 'stage_job_event', _dispatch)
    settings.worker_tmp_dir = tmp_path / 'work'

    upload_path = 'inbox/docproc-only-fail-job/docproc-only-fail-job.pdf'

    db = TestingSessionLocal()
    user = create_test_user(
        username='webhook_hook_user_docproc_fail', email='webhook_hook_user_docproc_fail@example.com'
    )
    db.add(Job(
        id='docproc-only-fail-job',
        original_filename='docproc-only-fail-job.pdf',
        upload_path=str(upload_path),
        upload_object_id=stored_upload(b'%PDF-1.4 fake upload content'),
        status=JobStatus.PENDING,
        owner_id=user.id,
        processing_info={'settings': {'storage_folder': 'inbox'}},
    ))
    db.commit()
    db.close()

    tasks.process_job('docproc-only-fail-job')  # must not raise

    db = TestingSessionLocal()
    job = db.get(Job, 'docproc-only-fail-job')
    assert job.status == JobStatus.FINISHED
    assert job.error_message is None
    db.close()


def test_process_job_failed_path_swallows_webhook_dispatch_errors(monkeypatch, tmp_path) -> None:
    """Companion to the FINISHED-path swallow test above: drives process_job
    into a FAILED terminal state (converter raises) with dispatch_job_event
    ALSO raising -- the job must still land FAILED with its real error
    message, not crash the task or mask the conversion failure with the
    webhook error.
    """
    from app.core.config import settings
    from app.workers import tasks

    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('conversion exploded')),
    )
    monkeypatch.setattr(tasks.webhook_tasks, 'stage_job_event', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('webhook boom')))
    settings.worker_tmp_dir = tmp_path / 'work'

    upload_path = 'inbox/hook-fail-job/hook-fail-job.pdf'

    db = TestingSessionLocal()
    user = create_test_user(username='webhook_hook_user5', email='webhook_hook_user5@example.com')
    db.add(Job(
        id='hook-fail-job',
        original_filename='hook-fail-job.pdf',
        upload_path=str(upload_path),
        upload_object_id=stored_upload(b'%PDF-1.4 fake upload content'),
        status=JobStatus.PENDING,
        owner_id=user.id,
        processing_info={'settings': {'storage_folder': 'inbox'}},
    ))
    db.commit()
    db.close()

    tasks.process_job('hook-fail-job')  # must not raise

    db = TestingSessionLocal()
    job = db.get(Job, 'hook-fail-job')
    assert job.status == JobStatus.FAILED
    assert 'conversion exploded' in (job.error_message or '')


# --- Outbox: deliveries commit together with the terminal status ----
#
# The completion hooks stage their delivery rows in the transaction that
# writes the job/run's terminal status and only enqueue after that commit:
# a worker that dies between the two, or a broker that refuses the message,
# can no longer leave a FINISHED/FAILED job without its delivery row (the
# reconciler re-sends a pending row whose message never arrived).

def _commit_snapshots(monkeypatch, module, job_id: str) -> list[tuple]:
    """Patch `module.SessionLocal` so every commit records, read through a
    separate session, the job's status and its delivery events as they
    stand in the database right after that commit."""
    from sqlalchemy import event as sa_event
    from sqlalchemy import select

    snapshots: list[tuple] = []

    def _factory():
        session = TestingSessionLocal()

        @sa_event.listens_for(session, 'after_commit')
        def _after_commit(_session) -> None:
            with TestingSessionLocal() as probe:
                status = probe.scalar(select(Job.status).where(Job.id == job_id))
                events = sorted(probe.scalars(select(WebhookDelivery.event).where(WebhookDelivery.job_id == job_id)))
            snapshots.append((status, events))

        return session

    monkeypatch.setattr(module, 'SessionLocal', _factory)
    return snapshots


def _first_commit_with(snapshots: list[tuple], status) -> list[str]:
    return next(events for job_status, events in snapshots if job_status == status)


def _job_with_hook(job_id: str, username: str, events: tuple[str, ...], *, extra_settings=None, **fields) -> str:
    upload_object_id = stored_upload(b'%PDF-1.4 outbox test')  # own session: before this one writes
    db = TestingSessionLocal()
    user = create_test_user(username=username, email=f'{username}@example.com')
    connection = _make_connection(db, user.id, events=events)
    db.query(Job).filter(Job.id == job_id).delete()
    db.add(Job(
        id=job_id,
        original_filename=f'{job_id}.pdf',
        upload_path=f'inbox/{job_id}/{job_id}.pdf',
        upload_object_id=upload_object_id,
        status=fields.pop('status', JobStatus.PENDING),
        owner_id=user.id,
        processing_info={'settings': {
            'storage_folder': 'inbox', 'webhook_connection_id': connection.id, **(extra_settings or {}),
        }},
        **fields,
    ))
    db.commit()
    db.close()
    return connection.id


def _job_deliveries(job_id: str) -> list[WebhookDelivery]:
    with TestingSessionLocal() as db:
        return db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job_id).order_by(WebhookDelivery.event).all()


def test_process_job_commits_deliveries_with_the_finished_status(monkeypatch, tmp_path) -> None:
    from app.workers import tasks

    _job_with_hook('outbox-finished', 'outbox_finished', ('job.finished', 'document.processed'))
    snapshots = _commit_snapshots(monkeypatch, tasks, 'outbox-finished')
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# outbox', {'page_count': 1}))
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        tasks.process_job('outbox-finished')  # the refused enqueue must not fail the job

    assert _first_commit_with(snapshots, JobStatus.FINISHED) == ['document.processed', 'job.finished']
    deliveries = _job_deliveries('outbox-finished')
    assert [(d.event, d.status) for d in deliveries] == [('document.processed', 'pending'), ('job.finished', 'pending')]
    with TestingSessionLocal() as db:
        assert db.get(Job, 'outbox-finished').status == JobStatus.FINISHED


def test_process_job_enqueues_only_after_the_commit(monkeypatch, tmp_path) -> None:
    from sqlalchemy import select

    from app.workers import tasks

    _job_with_hook('outbox-order', 'outbox_order', ('job.finished',))
    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# outbox', {'page_count': 1}))
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')
    seen: list[tuple] = []

    def _send_task(name, args=None, **kwargs):
        # What a worker picking the message up right away would read.
        with TestingSessionLocal() as probe:
            seen.append((name, probe.scalar(select(WebhookDelivery.status).where(WebhookDelivery.id == args[0]))))

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=_send_task):
        tasks.process_job('outbox-order')

    assert seen == [(webhook_tasks.DELIVER_TASK_NAME, 'pending')]


def test_process_job_failed_path_commits_job_failed_delivery_atomically(monkeypatch, tmp_path) -> None:
    from app.workers import tasks

    _job_with_hook('outbox-failed', 'outbox_failed', ('job.finished', 'job.failed'))
    snapshots = _commit_snapshots(monkeypatch, tasks, 'outbox-failed')
    monkeypatch.setattr(
        tasks, 'convert_to_markdown_with_details',
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('conversion exploded')),
    )
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        tasks.process_job('outbox-failed')

    assert _first_commit_with(snapshots, JobStatus.FAILED) == ['job.failed']
    assert [(d.event, d.status) for d in _job_deliveries('outbox-failed')] == [('job.failed', 'pending')]


def test_reaper_commits_job_failed_delivery_with_the_failed_status(monkeypatch) -> None:
    from app.workers import tasks

    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.job_stale_seconds * 3)
    _job_with_hook(
        'outbox-reaped', 'outbox_reaped', ('job.failed',),
        status=JobStatus.RUNNING, heartbeat_at=stale, claim_token='lost', recovery_count=settings.job_max_recoveries,
    )
    snapshots = _commit_snapshots(monkeypatch, tasks, 'outbox-reaped')
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)  # other modules' stale jobs

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        tasks.reap_stale_running_jobs()

    assert _first_commit_with(snapshots, JobStatus.FAILED) == ['job.failed']
    assert [(d.event, d.status) for d in _job_deliveries('outbox-reaped')] == [('job.failed', 'pending')]


def test_a_failing_stage_never_blocks_the_reaper(monkeypatch) -> None:
    from app.workers import tasks

    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.job_stale_seconds * 3)
    _job_with_hook(
        'outbox-reaped-boom', 'outbox_reaped_boom', ('job.failed',),
        status=JobStatus.RUNNING, heartbeat_at=stale, claim_token='lost', recovery_count=settings.job_max_recoveries,
    )
    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(tasks.process_job, 'delay', lambda *args: None)
    monkeypatch.setattr(
        tasks.webhook_tasks, 'stage_job_event', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('stage boom')),
    )

    tasks.reap_stale_running_jobs()

    with TestingSessionLocal() as db:
        assert db.get(Job, 'outbox-reaped-boom').status == JobStatus.FAILED
    assert _job_deliveries('outbox-reaped-boom') == []


def test_rows_staged_in_one_transaction_count_toward_the_cap(db_session, monkeypatch) -> None:
    db = db_session
    monkeypatch.setattr(webhook_tasks.settings, 'webhook_max_pending_deliveries_per_user', 1)
    user = create_test_user(username='outbox_cap_staged', email='outbox_cap_staged@example.com')
    connection = _make_connection(db, user.id, events=('job.finished', 'document.processed'))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    staged = webhook_tasks.stage_job_event(db, job, 'job.finished')
    staged += webhook_tasks.stage_job_event(db, job, 'document.processed')
    db.commit()
    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.enqueue_deliveries(staged)

    assert [(d.event, d.status) for d in _job_deliveries(job.id)] == [
        ('document.processed', 'failed'), ('job.finished', 'pending'),
    ]
    pending_id = next(d.id for d in staged if d.status == 'pending')
    mock_send_task.assert_called_once_with(webhook_tasks.DELIVER_TASK_NAME, args=[pending_id])


def test_stage_never_flushes_or_commits(db_session) -> None:
    db = db_session
    user = create_test_user(username='outbox_no_commit', email='outbox_no_commit@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)

    staged = webhook_tasks.stage_job_event(db, job, 'job.finished')

    assert len(staged) == 1 and staged[0] in db.new
    db.rollback()
    assert _job_deliveries(job.id) == []


def test_stage_run_event_rides_the_callers_commit(db_session) -> None:
    db = db_session
    user = create_test_user(username='outbox_run', email='outbox_run@example.com')
    connection = _make_connection(db, user.id, events=('import_run.finished',))
    run = _make_run(db, user.id, webhook_connection_id=connection.id)

    staged = webhook_tasks.stage_run_event(db, run)
    assert [(d.event, d.import_run_id) for d in staged] == [('import_run.finished', run.id)]
    assert staged[0] in db.new
    db.commit()
    with patch.object(webhook_tasks.celery_app, 'send_task') as mock_send_task:
        webhook_tasks.enqueue_deliveries(staged)
    mock_send_task.assert_called_once_with(webhook_tasks.DELIVER_TASK_NAME, args=[staged[0].id])


def test_enqueue_deliveries_logs_a_refused_message_and_goes_on(db_session, caplog) -> None:
    db = db_session
    user = create_test_user(username='outbox_enqueue', email='outbox_enqueue@example.com')
    connection = _make_connection(db, user.id, events=('job.finished', 'document.processed'))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)
    staged = webhook_tasks.stage_job_event(db, job, 'job.finished')
    staged += webhook_tasks.stage_job_event(db, job, 'document.processed')
    db.commit()

    with (
        caplog.at_level('ERROR', logger='app.workers.webhook_tasks'),
        patch.object(webhook_tasks.celery_app, 'send_task', side_effect=[ConnectionError('down'), None]) as send,
    ):
        webhook_tasks.enqueue_deliveries(staged)  # must not raise

    assert send.call_count == 2
    assert 'reconciler' in caplog.text


def test_stage_skips_the_delivery_while_the_schema_is_behind(db_session, monkeypatch, caplog) -> None:
    """New workers before the backend migrated: the INSERT would fail and
    take the caller's terminal commit with it, so the event is skipped."""
    from app.workers import schema_guard

    db = db_session
    user = create_test_user(username='outbox_schema_behind', email='outbox_schema_behind@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)
    monkeypatch.setattr(schema_guard, 'schema_lag', lambda probe: ('0076_collection_invites', '0077_webhook_delivery_lease'))

    with caplog.at_level('WARNING', logger='app.workers.webhook_tasks'):
        assert webhook_tasks.stage_job_event(db, job, 'job.finished') == []

    assert not [obj for obj in db.new if isinstance(obj, WebhookDelivery)]
    assert '0077_webhook_delivery_lease' in caplog.text


def test_the_schema_check_never_touches_the_callers_transaction(db_session, monkeypatch) -> None:
    from app.workers import schema_guard

    db = db_session
    user = create_test_user(username='outbox_schema_probe', email='outbox_schema_probe@example.com')
    connection = _make_connection(db, user.id, events=('job.failed',))
    job = _make_job(db, user.id, webhook_connection_id=connection.id)
    seen: list = []

    def _lag(probe):
        seen.append(probe)
        probe.rollback()  # what schema_lag does on a database without alembic_version
        return None

    monkeypatch.setattr(schema_guard, 'schema_lag', _lag)
    job.status = JobStatus.FAILED  # the caller's pending terminal write

    staged = webhook_tasks.stage_job_event(db, job, 'job.failed')

    assert seen and seen[0] is not db
    assert job in db.dirty and staged[0] in db.new
    db.commit()
    with TestingSessionLocal() as probe:
        assert probe.get(Job, job.id).status == JobStatus.FAILED


def test_vl_connection_gone_commits_job_failed_delivery_with_the_failed_status(monkeypatch, tmp_path) -> None:
    from app.workers import tasks

    _job_with_hook(
        'outbox-vl-gone', 'outbox_vl_gone', ('job.failed',), extra_settings={'vl_connection_id': 'no-such-vl'},
    )
    snapshots = _commit_snapshots(monkeypatch, tasks, 'outbox-vl-gone')
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        tasks.process_job('outbox-vl-gone')

    assert _first_commit_with(snapshots, JobStatus.FAILED) == ['job.failed']
    assert [(d.event, d.status) for d in _job_deliveries('outbox-vl-gone')] == [('job.failed', 'pending')]


def test_downgrade_stop_commits_job_failed_delivery_with_the_failed_status(monkeypatch, tmp_path) -> None:
    from app.workers import tasks

    stale = datetime.now(timezone.utc) - timedelta(seconds=settings.job_stale_seconds * 3)
    _job_with_hook(
        'outbox-downgrade', 'outbox_downgrade', ('job.failed',),
        status=JobStatus.RUNNING, heartbeat_at=stale, claim_token='lost', recovery_count=1,
    )
    snapshots = _commit_snapshots(monkeypatch, tasks, 'outbox-downgrade')
    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', lambda *a, **k: ('# never', {'page_count': 1}))
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')

    with patch.object(webhook_tasks.celery_app, 'send_task', side_effect=ConnectionError('broker unreachable')):
        tasks.process_job('outbox-downgrade', 'ppocrv6_medium')

    with TestingSessionLocal() as db:
        assert db.get(Job, 'outbox-downgrade').processing_info['execution']['suggested_profile_id'] == 'ppocrv6_tiny'
    assert _first_commit_with(snapshots, JobStatus.FAILED) == ['job.failed']
    assert [(d.event, d.status) for d in _job_deliveries('outbox-downgrade')] == [('job.failed', 'pending')]


def test_a_connection_deleted_before_the_commit_never_fails_the_terminal_write(db_session) -> None:
    """The staged INSERT runs at the caller's commit. A connection deleted
    after it was loaded must not turn that commit into a foreign-key error
    (on PostgreSQL the row lock makes the DELETE wait instead)."""
    db = db_session
    user = create_test_user(username='outbox_fk_race', email='outbox_fk_race@example.com')
    connection = _make_connection(db, user.id, events=('job.finished',))
    job = _make_job(db, user.id, status=JobStatus.RUNNING, webhook_connection_id=connection.id)
    loaded = db.get(WebhookConnection, connection.id)  # what _configured_connection saw
    with TestingSessionLocal() as other:
        other.delete(other.get(WebhookConnection, connection.id))
        other.commit()

    job.status = JobStatus.FINISHED
    staged = webhook_tasks._stage(db, loaded, user.id, 'job.finished', job_id=job.id)
    db.commit()  # must not raise

    assert staged is None
    with TestingSessionLocal() as probe:
        assert probe.get(Job, job.id).status == JobStatus.FINISHED
    assert _job_deliveries(job.id) == []


# --- Stable delivery id ---------------------------------------------------


def _capture_fetch(statuses, captured):
    class _FakeResponse:
        body = b'{}'

        def __init__(self, status_code):
            self.status_code = status_code

    def _fake_safe_fetch(url, *, method, headers, body, timeout, total_timeout, max_bytes, allowed_private_hosts):
        captured.append({'headers': dict(headers), 'body': body})
        return _FakeResponse(statuses.pop(0))

    return _fake_safe_fetch


def test_send_webhook_request_sends_delivery_id_header() -> None:
    payload = {'event': 'job.finished', 'timestamp': '2026-08-25T00:00:00+00:00'}
    captured: list[dict] = []
    with patch('app.services.webhooks.safe_fetch', side_effect=_capture_fetch([200, 200], captured)):
        send_webhook_request('https://example.com/hook', payload, 's3cret', allowed_private_hosts=frozenset(), delivery_id='d-123')
        send_webhook_request('https://example.com/hook', payload, 's3cret', allowed_private_hosts=frozenset())

    with_id, without_id = captured
    assert with_id['headers']['X-Weave-Ingest-Delivery-Id'] == 'd-123'
    # Not signed: the signature covers the body only and stays the same.
    assert with_id['headers']['X-Weave-Ingest-Signature'] == without_id['headers']['X-Weave-Ingest-Signature']
    expected_hex = hmac.new(b's3cret', with_id['body'], hashlib.sha256).hexdigest()
    assert with_id['headers']['X-Weave-Ingest-Signature'] == f'sha256={expected_hex}'
    # The connection test (no delivery row) sends none.
    assert 'X-Weave-Ingest-Delivery-Id' not in without_id['headers']


def test_deliver_webhook_retries_keep_the_same_delivery_id(db_session) -> None:
    db = db_session
    user = create_test_user(username='webhook_task_delivery_id', email='webhook_task_delivery_id@example.com')
    connection = _make_connection(db, user.id)
    job = _make_job(db, user.id)
    delivery = _make_delivery(db, connection, job_id=job.id, event='job.finished')
    delivery_id = delivery.id
    captured: list[dict] = []

    with (
        patch('app.services.webhooks.safe_fetch', side_effect=_capture_fetch([503, 200], captured)),
        patch.object(webhook_tasks.celery_app, 'send_task'),
    ):
        deliver_webhook(delivery_id)
        db.expire_all()
        db.get(WebhookDelivery, delivery_id).next_attempt_at = None  # the retry is due
        db.commit()
        deliver_webhook(delivery_id)

    assert len(captured) == 2
    assert [c['headers']['X-Weave-Ingest-Delivery-Id'] for c in captured] == [delivery_id, delivery_id]
    db.expire_all()
    assert db.get(WebhookDelivery, delivery_id).status == 'sent'
