"""GET /api/v1/portal/sidebar-summary (app/api/sidebar_summary.py): one
request for the sidebar's badges and activity count, each value equal to
what its own endpoint reports for the same caller."""

import uuid

from fastapi.testclient import TestClient

from app.main import app
from app.models.models import ImportRun, ImportRunStatus, Job, JobStatus, ReviewTask, UserRole
from tests.conftest import BROWSER_HEADERS, TestingSessionLocal, add_legacy_collection, create_test_user, login_as


def _user(prefix: str, role: UserRole = UserRole.USER):
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com', role=role)


def _space(owner) -> str:
    with TestingSessionLocal() as db:
        collection = add_legacy_collection(db, owner_id=owner.id, slug=f'sidebar-{uuid.uuid4().hex[:12]}', name='Sidebar')
        db.commit()
        return collection.id


def _job(owner_id: str, collection_id: str, status: JobStatus) -> None:
    with TestingSessionLocal() as db:
        db.add(Job(
            original_filename='doc.pdf', upload_path='/tmp/doc.pdf', status=status, owner_id=owner_id,
            result_markdown='# Doc\n', processing_info={'settings': {'collection_id': collection_id}},
        ))
        db.commit()


def _individual_counts(client) -> dict:
    def get(path):
        response = client.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    return {
        'review_documents': get('/api/v1/portal/documents?review_state=review&limit=1&offset=0')['total'],
        'review_tasks_open': get('/api/v1/portal/review-tasks/count')['open'],
        'changes_unread': get('/api/v1/portal/changes/count')['unread'],
        'active_work': (
            get('/api/v1/search?status=RUNNING&limit=0&offset=0')['total']
            + get('/api/v1/search?status=PENDING&limit=0&offset=0')['total']
            + len(get('/api/v1/import/runs?active=true')['items'])
        ),
    }


def _summary(client) -> dict:
    response = client.get('/api/v1/portal/sidebar-summary')
    assert response.status_code == 200, response.text
    return response.json()


def test_sidebar_summary_matches_individual_endpoints_and_respects_visibility():
    owner = _user('sidebar-owner')
    outsider = _user('sidebar-outsider')
    admin = _user('sidebar-admin', role=UserRole.ADMIN)
    space_id = _space(owner)
    _space(outsider)  # a grant of their own, so the knowledge-access gate lets them in
    _job(owner.id, space_id, JobStatus.FINISHED)
    _job(owner.id, space_id, JobStatus.RUNNING)
    _job(owner.id, space_id, JobStatus.PENDING)
    with TestingSessionLocal() as db:
        db.add(ReviewTask(collection_id=space_id, kind='unanswered', title='Offene Frage', cluster_key=uuid.uuid4().hex))
        db.add(ImportRun(
            owner_id=owner.id, scope_type='page', scope_value='1', status=ImportRunStatus.RUNNING,
            options={'max_pages': 1}, state={'frontier': [], 'visited': {}, 'errors': []},
        ))
        db.commit()

    owner_client = login_as(owner.username)
    owner_summary = _summary(owner_client)
    assert owner_summary == _individual_counts(owner_client)
    assert owner_summary['review_documents'] >= 1
    assert owner_summary['review_tasks_open'] >= 1
    assert owner_summary['active_work'] >= 3

    outsider_client = login_as(outsider.username)
    outsider_summary = _summary(outsider_client)
    assert outsider_summary == _individual_counts(outsider_client)
    assert outsider_summary == {'review_documents': 0, 'review_tasks_open': 0, 'changes_unread': 0, 'active_work': 0}

    admin_client = login_as(admin.username)
    assert _summary(admin_client) == _individual_counts(admin_client)


def test_sidebar_summary_requires_a_session():
    assert TestClient(app, headers=BROWSER_HEADERS).get('/api/v1/portal/sidebar-summary').status_code == 401
