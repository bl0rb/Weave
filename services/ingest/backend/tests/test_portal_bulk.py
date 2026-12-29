import uuid

import pytest

from app.models.models import Job, JobStatus
from app.services.security import rate_limiter
from app.workers import publication_tasks
from tests.conftest import TestingSessionLocal, create_test_user, login_as
from tests.test_portal import _collection, _configure, _db, _job


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    # /auth/login is rate-limited per client host, and TestClient always
    # presents as "testclient" -- shared bucket across every test unless
    # reset per test (see test_collections_api.py's identical fixture).
    rate_limiter.reset()
    yield


def test_skip_then_unskip_round_trip(monkeypatch):
    user = create_test_user(username=f'skip-{uuid.uuid4().hex[:8]}', email=f'skip-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    skipped = authed.post(f'/api/v1/portal/documents/{job.id}/skip')
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()['review_decision'] == 'skipped'

    listing = authed.get('/api/v1/portal/documents', params={'review_only': 'true'}).json()
    assert job.id not in [item['id'] for item in listing['items']]
    skipped_listing = authed.get('/api/v1/portal/documents', params={'review_state': 'skipped'}).json()
    assert job.id in [item['id'] for item in skipped_listing['items']]

    unskipped = authed.post(f'/api/v1/portal/documents/{job.id}/unskip')
    assert unskipped.status_code == 200
    assert unskipped.json()['review_decision'] is None
    listing_after = authed.get('/api/v1/portal/documents', params={'review_only': 'true'}).json()
    assert job.id in [item['id'] for item in listing_after['items']]


def test_review_state_review_excludes_released_job(monkeypatch):
    """Regression: the frontend's 'Zur Prüfung' tab sends review_state=review
    (not the legacy review_only=true) -- a released job must not leak into it."""
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    user = create_test_user(username=f'revstate-{uuid.uuid4().hex[:8]}', email=f'revstate-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    released = authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']})
    assert released.status_code == 202, released.text

    listing = authed.get('/api/v1/portal/documents', params={'review_state': 'review'}).json()
    assert job.id not in [item['id'] for item in listing['items']]


def test_review_total_ignores_superseded_versions(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    user = create_test_user(username=f'revtotal-{uuid.uuid4().hex[:8]}', email=f'revtotal-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    first = _job(user.id, collection)
    second = _job(user.id, collection, previous=first)
    authed = login_as(user.username)

    def review():
        listing = authed.get('/api/v1/portal/documents', params={'review_state': 'review'}).json()
        badge = authed.get('/api/v1/portal/sidebar-summary').json()['review_documents']
        stats = authed.get('/api/v1/portal/stats').json()
        assert (stats['spaces'][0]['review'], stats['review_waiting']) == (listing['total'], listing['total'])
        return [item['id'] for item in listing['items']], listing['total'], badge

    assert review() == ([second.id], 1, 1)
    preview = authed.get(f'/api/v1/portal/documents/{second.id}').json()
    released = authed.post(f'/api/v1/portal/documents/{second.id}/release', json={'markdown_sha256': preview['markdown_sha256']})
    assert released.status_code == 202, released.text
    assert review() == ([], 0, 0)


def test_skip_then_bulk_release_excludes_from_skipped_filter(monkeypatch):
    """Regression: skip -> bulk-release must not leave the job listed under
    review_state=skipped once it has an issued release."""
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    user = create_test_user(username=f'skiprel-{uuid.uuid4().hex[:8]}', email=f'skiprel-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    assert authed.post(f'/api/v1/portal/documents/{job.id}/skip').status_code == 200
    response = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'release'})
    assert response.status_code == 200, response.text
    assert response.json()['done'] == 1

    skipped_listing = authed.get('/api/v1/portal/documents', params={'review_state': 'skipped'}).json()
    assert job.id not in [item['id'] for item in skipped_listing['items']]


def test_review_only_and_review_state_skipped_combo_does_not_500():
    """Regression: review_state wins over the legacy review_only flag; both
    being present must not double-join DocumentRelease in the same query."""
    user = create_test_user(username=f'combo-{uuid.uuid4().hex[:8]}', email=f'combo-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    assert authed.post(f'/api/v1/portal/documents/{job.id}/skip').status_code == 200

    response = authed.get('/api/v1/portal/documents', params={'review_only': 'true', 'review_state': 'skipped'})
    assert response.status_code == 200, response.text
    assert job.id in [item['id'] for item in response.json()['items']]


def test_skip_forbidden_when_quality_gate_blocks_release():
    owner = create_test_user(username=f'owner-{uuid.uuid4().hex[:8]}', email=f'owner-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(owner.id)
    job = _job(owner.id, collection, quality='block')
    response = login_as(owner.username).post(f'/api/v1/portal/documents/{job.id}/skip')
    assert response.status_code == 403


def test_skip_conflicts_with_existing_release(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    user = create_test_user(username=f'rel-{uuid.uuid4().hex[:8]}', email=f'rel-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    released = authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']})
    assert released.status_code == 202, released.text
    response = authed.post(f'/api/v1/portal/documents/{job.id}/skip')
    assert response.status_code == 409


def test_bulk_release_mixed_permissions_and_quality_c(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    owner = create_test_user(username=f'bulk-owner-{uuid.uuid4().hex[:8]}', email=f'bulk-owner-{uuid.uuid4().hex[:8]}@example.com')
    other = create_test_user(username=f'bulk-other-{uuid.uuid4().hex[:8]}', email=f'bulk-other-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(owner.id)
    other_collection = _collection(other.id)
    good_job = _job(owner.id, collection)
    grade_c_job = _job(owner.id, collection, quality='block')
    with _db() as db:
        stored = db.get(Job, grade_c_job.id)
        stored.processing_info = {**stored.processing_info, 'execution': {'quality_gate': {'grade': 'C', 'recommendation': 'block'}}}
        db.commit()
    foreign_job = _job(other.id, other_collection)

    authed = login_as(owner.username)
    response = authed.post('/api/v1/portal/documents/bulk', json={
        'job_ids': [good_job.id, grade_c_job.id, foreign_job.id],
        'action': 'release',
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['done'] == 1
    error_ids = {error['job_id'] for error in body['errors']}
    assert grade_c_job.id in error_ids
    assert foreign_job.id in error_ids

    response2 = authed.post('/api/v1/portal/documents/bulk', json={
        'job_ids': [grade_c_job.id],
        'action': 'release',
        'accept_quality_warnings': True,
    })
    assert response2.status_code == 200
    assert response2.json()['done'] == 1


def test_bulk_delete_mixed_ownership():
    owner = create_test_user(username=f'del-owner-{uuid.uuid4().hex[:8]}', email=f'del-owner-{uuid.uuid4().hex[:8]}@example.com')
    other = create_test_user(username=f'del-other-{uuid.uuid4().hex[:8]}', email=f'del-other-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(owner.id)
    other_collection = _collection(other.id)
    own_job = _job(owner.id, collection)
    foreign_job = _job(other.id, other_collection)

    authed = login_as(owner.username)
    response = authed.post('/api/v1/portal/documents/bulk', json={
        'job_ids': [own_job.id, foreign_job.id],
        'action': 'delete',
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['done'] == 1
    assert any(error['job_id'] == foreign_job.id for error in body['errors'])
    with _db() as db:
        assert db.get(Job, own_job.id) is None
        assert db.get(Job, foreign_job.id) is not None


def test_bulk_delete_rejects_password_protected_job():
    """Regression: seeing a password-protected job (visibility) must not let
    bulk delete bypass the password check the single DELETE endpoint applies."""
    owner = create_test_user(username=f'del-pw-{uuid.uuid4().hex[:8]}', email=f'del-pw-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(owner.id)
    job = _job(owner.id, collection)
    with _db() as db:
        db.get(Job, job.id).password_hash = 'opaque-password-hash'
        db.commit()

    authed = login_as(owner.username)
    response = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'delete'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['done'] == 0
    assert any(error['job_id'] == job.id for error in body['errors'])
    with _db() as db:
        assert db.get(Job, job.id) is not None


def test_bulk_job_ids_over_limit_rejected():
    user = create_test_user(username=f'lim-{uuid.uuid4().hex[:8]}', email=f'lim-{uuid.uuid4().hex[:8]}@example.com')
    authed = login_as(user.username)
    response = authed.post('/api/v1/portal/documents/bulk', json={
        'job_ids': [str(uuid.uuid4()) for _ in range(101)],
        'action': 'delete',
    })
    assert response.status_code == 422


def test_park_moves_document_out_of_review_and_back():
    user = create_test_user(username=f'park-{uuid.uuid4().hex[:8]}', email=f'park-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    parked = authed.post(f'/api/v1/portal/documents/{job.id}/park')
    assert parked.status_code == 200, parked.text
    assert parked.json()['review_decision'] == 'parked'

    review = authed.get('/api/v1/portal/documents', params={'review_state': 'review'}).json()
    assert job.id not in [item['id'] for item in review['items']]
    parked_listing = authed.get('/api/v1/portal/documents', params={'review_state': 'parked'}).json()
    assert job.id in [item['id'] for item in parked_listing['items']]
    skipped_listing = authed.get('/api/v1/portal/documents', params={'review_state': 'skipped'}).json()
    assert job.id not in [item['id'] for item in skipped_listing['items']]

    resumed = authed.post(f'/api/v1/portal/documents/{job.id}/unskip')
    assert resumed.status_code == 200
    assert resumed.json()['review_decision'] is None


def test_bulk_park_sets_decision():
    user = create_test_user(username=f'bpark-{uuid.uuid4().hex[:8]}', email=f'bpark-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    response = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'park'})
    assert response.status_code == 200, response.text
    assert response.json()['done'] == 1
    assert authed.get(f'/api/v1/portal/documents/{job.id}').json()['review_decision'] == 'parked'


def _failed(job_id: str, *, error: str = '(psycopg.errors.UndefinedColumn) column users.advanced_options_enabled does not exist', **fields) -> None:
    db = TestingSessionLocal()
    try:
        job = db.get(Job, job_id)
        job.status = JobStatus.FAILED
        job.error_message = error
        info = dict(job.processing_info or {})
        info['settings'] = {**info.get('settings', {}), 'profile_id': 'ppocrv6_tiny', 'mode': 'collection'}
        info['execution'] = {'status': 'failed', 'error': error}
        job.processing_info = info
        for key, value in fields.items():
            setattr(job, key, value)
        db.commit()
    finally:
        db.close()


def test_bulk_retry_requeues_failed_documents_with_their_profile(monkeypatch, process_job_lanes):
    """Regression: a failed document offered only "delete" in the portal; the
    bulk `retry` action requeues it with its previous profile and clears the
    stored error."""
    queued: list[tuple] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda *args: queued.append(args))
    user = create_test_user(username=f'retry-{uuid.uuid4().hex[:8]}', email=f'retry-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    first, second = _job(user.id, collection), _job(user.id, collection)
    _failed(first.id)
    _failed(second.id)
    authed = login_as(user.username)

    response = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [first.id, second.id], 'action': 'retry'})

    assert response.status_code == 200, response.text
    assert response.json() == {'done': 2, 'errors': []}
    assert [args[0] for args in queued] == [first.id, second.id]
    assert all(args[2] == 'collection' for args in queued)
    db = TestingSessionLocal()
    try:
        for job_id in (first.id, second.id):
            job = db.get(Job, job_id)
            assert job.status == JobStatus.PENDING
            assert job.error_message is None
            assert job.processing_info['execution']['status'] == 'requeued'
            assert job.processing_info['settings']['profile_id'] == 'ppocrv6_tiny'
    finally:
        db.close()
    # A bulk action stays on the bulk lane.
    assert process_job_lanes == []


def test_bulk_retry_refuses_documents_that_did_not_fail(monkeypatch):
    queued: list[tuple] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda *args: queued.append(args))
    user = create_test_user(username=f'retryok-{uuid.uuid4().hex[:8]}', email=f'retryok-{uuid.uuid4().hex[:8]}@example.com')
    collection = _collection(user.id)
    finished = _job(user.id, collection)
    protected = _job(user.id, collection)
    _failed(protected.id, password_hash='hash')
    authed = login_as(user.username)

    response = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [finished.id, protected.id], 'action': 'retry'})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['done'] == 0
    assert [error['job_id'] for error in body['errors']] == [finished.id, protected.id]
    assert queued == []
    db = TestingSessionLocal()
    try:
        assert db.get(Job, finished.id).status == JobStatus.FINISHED
        assert db.get(Job, protected.id).status == JobStatus.FAILED
    finally:
        db.close()


def test_bulk_retry_needs_visibility(monkeypatch):
    queued: list[tuple] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda *args: queued.append(args))
    owner = create_test_user(username=f'retryown-{uuid.uuid4().hex[:8]}', email=f'retryown-{uuid.uuid4().hex[:8]}@example.com')
    stranger = create_test_user(username=f'retryoth-{uuid.uuid4().hex[:8]}', email=f'retryoth-{uuid.uuid4().hex[:8]}@example.com')
    job = _job(owner.id, _collection(owner.id))
    _failed(job.id)

    response = login_as(stranger.username).post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'retry'})

    assert response.status_code == 200, response.text
    assert response.json()['done'] == 0
    assert queued == []


def test_bulk_retry_reports_unreachable_queue(monkeypatch):
    def _broker_down(*args):
        raise ConnectionError('broker down')

    monkeypatch.setattr('app.api.routes.process_job.delay', _broker_down)
    user = create_test_user(username=f'retryq-{uuid.uuid4().hex[:8]}', email=f'retryq-{uuid.uuid4().hex[:8]}@example.com')
    job = _job(user.id, _collection(user.id))
    _failed(job.id)

    response = login_as(user.username).post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'retry'})

    assert response.status_code == 200, response.text
    assert response.json()['done'] == 0
    assert [error['job_id'] for error in response.json()['errors']] == [job.id]


def test_bulk_release_accepts_a_repeated_document_id(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'repeated-{suffix}', email=f'repeated-{suffix}@example.com')
    collection = _collection(user.id)
    first, second = _job(user.id, collection), _job(user.id, collection)
    response = login_as(user.username).post(
        '/api/v1/portal/documents/bulk', json={'job_ids': [first.id, second.id, first.id], 'action': 'release'},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {'done': 2, 'errors': []}
