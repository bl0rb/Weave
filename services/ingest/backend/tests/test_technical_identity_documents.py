"""Technical identities (`wti_` tokens) on this service's document APIs: the
route allowlist, the narrowing to the granted spaces, and uploads whose
author is an identity instead of a user."""

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import delete, inspect, select

from app.api.deps import (
    TECHNICAL_IDENTITY_ROUTES,
    get_api_artifact_reader,
    get_current_user,
    get_knowledge_reader,
)
from app.core.config import settings
from app.main import app
from app.models.models import (
    ClientCertificate,
    Collection,
    CollectionGrant,
    CollectionRole,
    CollectionVisibility,
    DocumentRelease,
    Job,
    JobArtifact,
    JobStatus,
    Team,
    TechnicalIdentity,
    TechnicalIdentityAudit,
    User,
    UserRole,
)
from app.services import reingest, security
from app.services.technical_identity import transient_user
from app.workers import tasks
from conftest import TestingSessionLocal, create_test_user, login_as, stored_upload

ALL_SCOPES = ['search', 'chat', 'documents:read', 'documents:write', 'benchmark']
MARKDOWN = '---\nengine: paddleocr\nprocessed_at: now\n---\n\n# Guide\n'


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    security.rate_limiter.reset()
    monkeypatch.setattr('app.api.routes._active_process_job_ids', lambda db: set())
    monkeypatch.setattr('app.api.portal._active_process_job_ids', lambda db: set())
    monkeypatch.setattr('app.api.portal_benchmark._active_process_job_ids', lambda db: set())
    yield
    # The suite shares one database, and other modules list every identity.
    with TestingSessionLocal() as db:
        db.execute(delete(TechnicalIdentityAudit))
        db.execute(delete(TechnicalIdentity))
        db.execute(delete(ClientCertificate))
        db.commit()


@pytest.fixture
def queued(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda *args: calls.append(args))
    monkeypatch.setattr('app.api.portal_benchmark.process_job.delay', lambda *args: calls.append(args))
    return calls


def _space(prefix: str, **fields) -> Collection:
    with TestingSessionLocal() as db:
        owner = User(username=f'space-owner-{uuid.uuid4().hex[:8]}', email=f'{uuid.uuid4().hex}@example.com')
        team = Team(name=f'space-team-{uuid.uuid4().hex[:8]}')
        db.add_all([owner, team])
        db.flush()
        fields.setdefault('visibility', CollectionVisibility.RESTRICTED)
        space = Collection(
            slug=f'{prefix}-{uuid.uuid4().hex[:8]}', name=prefix, created_by_id=owner.id, responsible_team_id=team.id,
            **fields,
        )
        space.grants.append(CollectionGrant(user_id=owner.id, role=CollectionRole.OWNER))
        db.add(space)
        db.commit()
        db.refresh(space)
        db.expunge(space)
        return space


def _identity(spaces=(), scopes=ALL_SCOPES, **fields) -> tuple[str, str]:
    """(identity id, raw token)"""
    token = f'wti_{uuid.uuid4().hex}'
    with TestingSessionLocal() as db:
        identity = TechnicalIdentity(
            name=f'Agent {uuid.uuid4().hex[:6]}', token_hash=security.hash_session_token(token), token_prefix=token[:9],
            allowed_collections=[getattr(space, 'slug', space) for space in spaces], scopes=list(scopes), **fields,
        )
        db.add(identity)
        db.commit()
        return identity.id, token


def _client(token: str) -> TestClient:
    return TestClient(app, headers={'Authorization': f'Bearer {token}'})


def _name(identity_id: str) -> str:
    with TestingSessionLocal() as db:
        return db.get(TechnicalIdentity, identity_id).name


def _job(space: Collection | None, *, release: bool = False, **fields) -> Job:
    with TestingSessionLocal() as db:
        fields.setdefault('status', JobStatus.FINISHED)
        fields.setdefault('result_markdown', MARKDOWN)
        fields.setdefault('original_filename', f'{uuid.uuid4().hex[:8]}.pdf')
        job = Job(
            upload_path='/tmp/guide.pdf', content_sha256='a' * 64,
            processing_info={
                'settings': {'collection_id': space.id, 'profile_id': 'ppocrv6_tiny'} if space is not None else {},
                'execution': {'quality_gate': {'grade': 'A', 'recommendation': 'allow'}},
            },
            **fields,
        )
        db.add(job)
        db.flush()
        if release:
            db.add(DocumentRelease(
                id=str(uuid.uuid4()), job_id=job.id, markdown_snapshot=MARKDOWN, markdown_sha256='b' * 64,
                payload={'markdown_sha256': 'b' * 64}, status='sent',
            ))
        db.commit()
        db.refresh(job)
        db.expunge(job)
        return job


def _upload(client: TestClient, space: Collection, name: str = 'guide.pdf', content: bytes = b'%PDF-1.4 x', **data):
    data.setdefault('profile_id', 'ppocrv6_tiny')
    return client.post(
        f'/api/v1/collections/{space.id}/upload', files={'file': (name, content, 'application/pdf')}, data=data,
    )


def _references_to_users(job_id: str) -> dict[str, str | None]:
    """Every foreign key to `users` on the job row."""
    with TestingSessionLocal() as db:
        job = db.get(Job, job_id)
        return {
            column.name: getattr(job, column.name)
            for column in Job.__table__.columns if any(fk.column.table.name == 'users' for fk in column.foreign_keys)
        }


# --- the allowlist -----------------------------------------------------------

def _uses_user_auth(dependant) -> bool:
    return dependant is not None and (
        dependant.call in (get_current_user, get_knowledge_reader, get_api_artifact_reader)
        or any(_uses_user_auth(child) for child in dependant.dependencies)
    )


# Through the route contexts, not app.routes itself: that holds one entry per
# included router, so a plain loop over it would prove nothing.
USER_ROUTES = sorted({
    (method, context.path)
    for context in iter_route_contexts(app.routes)
    if _uses_user_auth(getattr(context, 'dependant', None))
    for method in context.methods
})


def _url(template: str) -> str:
    return template.replace(':path}', '}').format_map(_DummyIds())


class _DummyIds(dict):
    def __missing__(self, key: str) -> str:
        return str(uuid.uuid4())


def test_the_route_inventory_is_complete():
    assert len(USER_ROUTES) > 150
    assert set(TECHNICAL_IDENTITY_ROUTES) <= set(USER_ROUTES)
    for route in [
        ('POST', '/api/v1/auth/tokens'),
        ('GET', '/api/v1/auth/me'),
        ('GET', '/api/v1/auth/admin/technical-identities'),
        ('POST', '/api/v1/portal/documents/{job_id}/release'),
        ('DELETE', '/api/v1/jobs/{job_id}'),
        ('GET', '/api/v1/collections/registry'),
    ]:
        assert route in USER_ROUTES and route not in TECHNICAL_IDENTITY_ROUTES


def test_every_route_outside_the_allowlist_is_closed_with_all_scopes():
    space = _space('allowlist', visibility=CollectionVisibility.PUBLIC)
    _, token = _identity([space])
    client = _client(token)
    closed = [route for route in USER_ROUTES if route not in TECHNICAL_IDENTITY_ROUTES]
    wrong = {}
    for method, template in closed:
        response = client.request(method, _url(template))
        if (response.status_code, response.json()) != (403, {'detail': 'not available for technical identities'}):
            wrong[(method, template)] = (response.status_code, response.text[:200])
    assert wrong == {}
    assert len(closed) == len(USER_ROUTES) - len(TECHNICAL_IDENTITY_ROUTES)


@pytest.mark.parametrize('scopes', [[], ['search', 'chat'], ['benchmark'], ['documents:read'], ['documents:write']])
def test_listed_routes_need_one_of_their_scopes(scopes):
    space = _space('scopes')
    _, token = _identity([space], scopes)
    client = _client(token)
    for (method, template), required in TECHNICAL_IDENTITY_ROUTES.items():
        response = client.request(method, _url(template))
        refused = (response.status_code, response.json().get('detail')) == (403, 'scope not granted')
        assert refused is required.isdisjoint(scopes), (method, template, response.status_code, response.text)


# --- verification ------------------------------------------------------------

@pytest.mark.parametrize('fields', [
    {'revoked_at': datetime.now(timezone.utc)},
    {'enabled': False},
    {'expires_at': datetime.now(timezone.utc) - timedelta(seconds=1)},
])
def test_inactive_identity_is_401_and_only_logged(fields, caplog):
    identity_id, token = _identity([_space('inactive')], **fields)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            response = _client(token).get('/api/v1/collections')
            assert (response.status_code, response.json()) == (401, {'detail': 'Not authenticated'})
    with TestingSessionLocal() as db:
        assert db.scalars(select(TechnicalIdentityAudit)).all() == []
        assert db.get(TechnicalIdentity, identity_id).last_used_at is None
    assert f'technical identity {identity_id} denied' in caplog.text
    assert f'caller={identity_id} route=GET /api/v1/collections params={{}} collections=[] status=401' in caplog.text
    assert token not in caplog.text


def test_unknown_token_is_401():
    assert _client('wti_never-issued').get('/api/v1/collections').status_code == 401


@pytest.mark.parametrize('auth_mode', ['mtls', 'bearer_mtls'])
def test_identity_that_needs_a_certificate_is_401(auth_mode):
    now = datetime.now(timezone.utc)
    with TestingSessionLocal() as db:
        certificate = ClientCertificate(
            name='Agent', certificate_pem='pem', fingerprint_sha256=uuid.uuid4().hex * 2, subject='CN=a', issuer='CN=a',
            serial_number='01', not_before=now - timedelta(days=1), not_after=now + timedelta(days=1),
        )
        db.add(certificate)
        db.commit()
        certificate_id, fingerprint = certificate.id, certificate.fingerprint_sha256
    _, token = _identity([_space('mtls')], auth_mode=auth_mode, client_certificate_id=certificate_id)
    response = _client(token).get('/api/v1/collections', headers={'X-Client-Cert-Fingerprint': fingerprint})
    assert response.status_code == 401


def test_call_is_logged_without_query_string_and_touches_last_used(caplog):
    space = _space('log')
    identity_id, token = _identity([space], ['documents:read'])
    job = _job(space)
    foreign = _space('log-foreign')
    with caplog.at_level(logging.INFO):
        assert _client(token).get(f'/api/v1/collections/{foreign.id}').status_code == 404
        assert _client(token).get(f'/api/v1/jobs/{job.id}/preview?password=geheim').status_code == 200
        assert _client(token).get('/api/v1/auth/me').status_code == 403
    assert (
        f'document api call: kind=technical caller={identity_id} route=GET /api/v1/jobs/{{job_id}}/preview '
        f"params={{'job_id': '{job.id}'}} collections=['{space.slug}'] status=200"
    ) in caplog.text
    document_lines = [r.getMessage() for r in caplog.records if r.name in ('app.api.deps', 'app.core.technical_audit')]
    # Refused by the space or the route: the line says so.
    assert [line.rsplit(' ', 1)[-1] for line in document_lines] == ['status=404', 'status=200', 'status=403']
    assert 'route=GET /api/v1/auth/me params={} ' in document_lines[-1]
    assert not any('geheim' in line or token in line for line in document_lines)
    with TestingSessionLocal() as db:
        assert db.get(TechnicalIdentity, identity_id).last_used_at is not None


def test_caller_is_never_a_database_user():
    identity_id, token = _identity([_space('transient')])
    with TestingSessionLocal() as db:
        user = transient_user(db, db.get(TechnicalIdentity, identity_id))
        assert inspect(user).transient and user not in db
        assert user.role == UserRole.USER and user.team_ids == []
    assert _client(token).get('/api/v1/collections').status_code == 200
    with TestingSessionLocal() as db:
        assert db.get(User, identity_id) is None


# --- spaces ------------------------------------------------------------------

def test_only_assigned_spaces_are_visible_and_carry_no_people():
    granted, public = _space('granted'), _space('public', visibility=CollectionVisibility.PUBLIC)
    chat_only = _space('chat-only', chat_only=True)
    _, token = _identity([granted, chat_only], ['documents:read'])
    client = _client(token)

    items = client.get('/api/v1/collections').json()['items']
    assert [item['slug'] for item in items] == [granted.slug]
    detail = client.get(f'/api/v1/collections/{granted.id}').json()
    for answer in (items[0], detail):
        assert answer['grants'] == []
        assert answer['created_by'] is None and answer['responsible_team'] is None
        assert answer['email'] == '' and answer['department'] == ''
        assert answer['role'] == 'member' and answer['can_manage'] is False
        assert answer['can_upload'] is False
    for hidden in (public, chat_only):
        assert client.get(f'/api/v1/collections/{hidden.id}').status_code == 404

    _, writer = _identity([granted], ['documents:write'])
    assert _client(writer).get(f'/api/v1/collections/{granted.id}').json()['can_upload'] is True


def test_answers_name_nobody_and_job_status_carries_no_content():
    space = _space('names')
    name = f'ti-docs-person-{uuid.uuid4().hex[:8]}'
    create_test_user(username=name, email=f'{name}@example.com')
    with TestingSessionLocal() as db:
        person_id = db.scalar(select(User.id).where(User.username == name))
    job = _job(space, owner_id=person_id)
    info = {
        'settings': {'collection_id': space.id},
        'execution': {'quality_gate': {'findings': [{'text': 'IBAN Herr Geheim'}]}},
        'portal_edit': {'by': name, 'at': '2026-12-01T00:00:00+00:00'},
    }
    with TestingSessionLocal() as db:
        db.get(Job, job.id).processing_info = info
        db.commit()

    _, writer = _identity([space], ['documents:write'])
    status_answer = _client(writer).get(f'/api/v1/jobs/{job.id}')
    assert status_answer.status_code == 200
    assert status_answer.json()['processing_info'] is None and status_answer.json()['owner'] is None
    # Walking through everybody's documents is reading.
    assert _client(writer).get(f'/api/v1/collections/{space.id}').json()['job_ids'] == []

    _, reader = _identity([space], ['documents:read'])
    client = _client(reader)
    assert client.get(f'/api/v1/collections/{space.id}').json()['job_ids'] == [job.id]
    for path in (f'/api/v1/jobs/{job.id}', '/api/v1/jobs', f'/api/v1/jobs/{job.id}/versions', '/api/v1/portal/documents'):
        answer = client.get(path)
        assert answer.status_code == 200 and name not in answer.text, path
    source = client.get(f'/api/v1/portal/documents/{job.id}').json()['source']
    assert source['uploaded_by'] is None and source['edited_by'] is None

    person_view = _admin().get(f'/api/v1/jobs/{job.id}').json()
    assert person_view['processing_info'] == info and person_view['owner']['username'] == name


def test_identity_without_spaces_gets_nothing():
    _space('public', visibility=CollectionVisibility.PUBLIC)
    _, token = _identity([])
    response = _client(token).get('/api/v1/collections')
    assert (response.status_code, response.json()['detail']) == (403, 'No knowledge space access')


def test_documents_outside_the_assigned_spaces_do_not_exist(monkeypatch):
    monkeypatch.setattr('app.api.portal_indexing.fetch_indexing_status', lambda references: {})
    granted = _space('granted')
    foreign = _space('foreign', visibility=CollectionVisibility.PUBLIC)
    identity_id, token = _identity([granted])
    client = _client(token)
    own = _job(granted, release=True)
    # Also its own upload once the space is no longer assigned, and a job
    # outside any space.
    hidden = [_job(foreign, release=True, technical_identity_id=identity_id), _job(None, technical_identity_id=identity_id)]

    def release_id(job):
        with TestingSessionLocal() as db:
            return db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job.id))

    assert [item['id'] for item in client.get('/api/v1/jobs').json()['items']] == [own.id]
    portal = client.get('/api/v1/portal/documents').json()
    assert [item['id'] for item in portal['items']] == [own.id] and portal['total'] == 1
    ids = [('job_id', job.id) for job in (own, *hidden)]
    indexing = client.get('/api/v1/portal/indexing-status', params=ids).json()['items']
    assert [item['job_id'] for item in indexing] == [own.id]
    for job, expected in [(own, 200), *((job, 404) for job in hidden)]:
        for path in ('', '/versions', '/preview', '/download'):
            assert client.get(f'/api/v1/jobs/{job.id}{path}').status_code == expected, (path, expected)
        assert client.get(f'/api/v1/portal/documents/{job.id}').status_code == expected
    assert client.get(f'/api/v1/portal/releases/{release_id(own)}/download').text == MARKDOWN
    assert client.get(f'/api/v1/portal/releases/{release_id(hidden[0])}/download').status_code == 404


def test_release_artifact_is_readable_in_an_assigned_space_only():
    granted, foreign = _space('granted'), _space('foreign')
    _, token = _identity([granted], ['documents:read'])
    for space, expected in ((granted, 200), (foreign, 404)):
        job = _job(space, release=True)
        object_id = stored_upload(b'png-bytes')
        with TestingSessionLocal() as db:
            db.add(JobArtifact(
                job_id=job.id, kind='image', filename='a.png', content_type='image/png', object_id=object_id, size_bytes=9,
                sha256='c' * 64,
            ))
            db.commit()
            release_id = db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == job.id))
        assert _client(token).get(f'/api/v1/portal/releases/{release_id}/artifacts/a.png').status_code == expected


def test_portal_answers_offer_no_action_that_stays_with_people(monkeypatch):
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'secret')
    space = _space('flags')
    job = _job(space)
    _, token = _identity([space])
    client = _client(token)
    assert client.get('/api/v1/portal/documents').json()['items'][0]['can_release'] is False
    detail = client.get(f'/api/v1/portal/documents/{job.id}').json()
    assert [detail[key] for key in ('can_release', 'can_edit', 'can_reprocess', 'can_benchmark')] == [False] * 4


def test_classification_is_readable_but_never_set_by_an_identity():
    """It names nobody, and the search reports it with every hit anyway."""
    space = _space('classified', classification='public')
    job = _job(space, release=True)
    with TestingSessionLocal() as db:
        db.get(Job, job.id).classification = 'confidential'
        db.commit()
    _, token = _identity([space])
    client = _client(token)
    assert client.get(f'/api/v1/collections/{space.id}').json()['classification'] == 'public'
    detail = client.get(f'/api/v1/portal/documents/{job.id}').json()
    assert detail['classification'] == {
        'classification': 'confidential', 'space_classification': 'public', 'can_edit': False,
    }
    for response in (
        client.put(f'/api/v1/portal/documents/{job.id}/classification', json={'classification': 'public'}),
        client.patch(f'/api/v1/collections/{space.id}', json={'classification': 'confidential'}),
    ):
        assert (response.status_code, response.json()['detail']) == (403, 'not available for technical identities')
    with TestingSessionLocal() as db:
        assert db.get(Job, job.id).classification == 'confidential'


# --- uploads -----------------------------------------------------------------

def test_upload_belongs_to_the_identity_and_never_references_users(queued):
    space = _space('upload')
    identity_id, token = _identity([space], ['documents:write'])
    client = _client(token)
    response = _upload(client, space)
    assert response.status_code == 200, response.text
    job_id = response.json()['job_id']
    assert [call[0] for call in queued] == [job_id]
    assert _references_to_users(job_id) == {'owner_id': None, 'last_reviewed_by_id': None}
    with TestingSessionLocal() as db:
        job = db.get(Job, job_id)
        assert job.technical_identity_id == identity_id
        assert identity_id not in str(job.processing_info)
        assert db.get(User, identity_id) is None

    owner = {'id': identity_id, 'username': _name(identity_id)}
    assert client.get(f'/api/v1/jobs/{job_id}').json()['owner'] == owner
    # The same bytes again: a duplicate; changed bytes: the next version.
    assert _upload(client, space).status_code == 409
    second = _upload(client, space, content=b'%PDF-1.4 y').json()['job_id']
    with TestingSessionLocal() as db:
        assert (db.get(Job, second).previous_job_id, db.get(Job, second).document_version) == (job_id, 2)


def test_upload_needs_a_profile_because_nobody_could_start_it(queued):
    space = _space('profile')
    _, token = _identity([space])
    response = _upload(_client(token), space, profile_id=' ')
    assert (response.status_code, response.json()['detail']) == (
        422, 'profile_id is required for technical identities'
    )
    with TestingSessionLocal() as db:
        assert db.scalars(select(Job).where(Job.technical_identity_id.is_not(None))).all() == []
    assert queued == []


def test_upload_outside_the_assigned_spaces_is_refused(queued):
    public, chat_only = _space('public', visibility=CollectionVisibility.PUBLIC), _space('chat-only', chat_only=True)
    _, token = _identity([_space('other'), chat_only])
    for space in (public, chat_only):
        assert _upload(_client(token), space).status_code == 404
    assert queued == []


def _admin() -> TestClient:
    name = f'ti-docs-admin-{uuid.uuid4().hex[:8]}'
    create_test_user(username=name, email=f'{name}@example.com', role=UserRole.ADMIN)
    return login_as(name)


def test_uploader_is_shown_as_the_identity_everywhere():
    space = _space('shown')
    identity_id, token = _identity([space])
    name = _name(identity_id)
    job = _job(space, technical_identity_id=identity_id)
    for client in (_admin(), _client(token)):
        listed = next(item for item in client.get('/api/v1/jobs').json()['items'] if item['id'] == job.id)
        assert listed['owner'] == {'id': identity_id, 'username': name}
        assert client.get(f'/api/v1/jobs/{job.id}/versions').json()['items'][0]['uploaded_by'] == name
        items = client.get('/api/v1/portal/documents', params={'collection_id': space.id}).json()['items']
        assert items[0]['source']['uploaded_by'] == name
        detail = client.get(f'/api/v1/portal/documents/{job.id}').json()
        assert detail['source']['uploaded_by'] == name
        frontmatter = detail['markdown'].split('---')[1]
        assert f'uploaded_by: {name}' in frontmatter and 'team:' not in frontmatter
    exported = _admin().get(f'/api/v1/jobs/{job.id}/export.json').json()
    assert exported['uploader'] == {'username': name, 'team': None}


def test_worker_writes_the_identity_into_the_frontmatter(monkeypatch, tmp_path):
    space = _space('worker')
    identity_id, _ = _identity([space])
    job = _job(
        space, status=JobStatus.PENDING, result_markdown=None, technical_identity_id=identity_id,
        upload_object_id=stored_upload(b'%PDF-1.4 w'), upload_mime_type='application/pdf', upload_size_bytes=10,
    )
    monkeypatch.setattr(tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(settings, 'worker_tmp_dir', tmp_path / 'work')
    seen: list = []

    def convert(*args, **kwargs):
        seen.extend([*args, *kwargs.values()])
        return '# ok', {'page_count': 1}

    monkeypatch.setattr(tasks, 'convert_to_markdown_with_details', convert)
    tasks.process_job(job.id)
    metadata = next(value for value in seen if isinstance(value, dict) and 'uploaded_by' in value)
    assert (metadata['uploaded_by'], metadata['team']) == (_name(identity_id), None)
    with TestingSessionLocal() as db:
        assert db.get(Job, job.id).status == JobStatus.FINISHED


def test_copies_of_an_upload_keep_the_identity(queued):
    from app.api.portal import _new_edit_version

    space = _space('copies')
    identity_id, _ = _identity([space])
    for make_copy in (_new_edit_version, reingest._new_version):
        job = _job(space, technical_identity_id=identity_id)
        with TestingSessionLocal() as db:
            copy = make_copy(db, db.get(Job, job.id))
            assert (copy.owner_id, copy.technical_identity_id) == (None, identity_id)
            db.rollback()

    job, admin = _job(space, technical_identity_id=identity_id), _admin()
    digest = admin.get(f'/api/v1/portal/documents/{job.id}').json()['markdown_sha256']
    started = admin.post(f'/api/v1/portal/documents/{job.id}/benchmark', json={
        'profile_ids': ['ppocrv6_tiny', 'ppocrv6_small', 'ppocrv6_medium'], 'markdown_sha256': digest,
    })
    assert started.status_code == 202, started.text
    with TestingSessionLocal() as db:
        variants = db.scalars(select(Job).where(Job.benchmark_run_id == started.json()['id'])).all()
        assert len(variants) == 3
        assert {(variant.owner_id, variant.technical_identity_id) for variant in variants} == {(None, identity_id)}


def test_claiming_ownerless_jobs_leaves_identity_uploads_alone():
    space = _space('claim')
    identity_id, _ = _identity([space])
    uploaded, legacy = _job(space, technical_identity_id=identity_id), _job(space)
    admin = _admin()
    admin_id = admin.get('/api/v1/auth/me').json()['id']
    assert admin.post('/api/v1/auth/admin/jobs/claim-ownerless', json={'owner_id': admin_id}).status_code == 200
    with TestingSessionLocal() as db:
        assert db.get(Job, uploaded.id).owner_id is None
        assert db.get(Job, legacy.id).owner_id == admin_id


# --- reindex, and the review workflow staying with people --------------------

def test_reindex_only_in_assigned_spaces_and_upload_is_released_by_a_person(monkeypatch):
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'secret')
    delivered: list[str] = []
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', delivered.append)
    granted, foreign = _space('granted'), _space('foreign', visibility=CollectionVisibility.PUBLIC)
    identity_id, token = _identity([granted], ['documents:write'])
    client = _client(token)

    job, other = _job(granted, technical_identity_id=identity_id), _job(foreign, release=True)
    body = {'markdown_sha256': 'a' * 64}
    assert client.post(f'/api/v1/portal/documents/{job.id}/release', json=body).status_code == 403
    admin = _admin()
    digest = admin.get(f'/api/v1/portal/documents/{job.id}').json()['markdown_sha256']
    released = admin.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': digest})
    assert released.status_code == 202, released.text
    with TestingSessionLocal() as db:
        payload = db.get(DocumentRelease, released.json()['id']).payload
        assert payload['frontmatter']['uploaded_by'] == _name(identity_id)

    delivered.clear()
    assert client.post(f'/api/v1/portal/documents/{job.id}/reindex').status_code == 200
    assert client.post(f'/api/v1/portal/collections/{granted.id}/reindex').json() == {'requeued': 1}
    assert delivered == [released.json()['id']] * 2
    assert client.post(f'/api/v1/portal/documents/{other.id}/reindex').status_code == 404
    assert client.post(f'/api/v1/portal/collections/{foreign.id}/reindex').status_code == 403
