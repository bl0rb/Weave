import hashlib
import io
import json
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.models import (
    Collection,
    CollectionGrant,
    CollectionRole,
    DocumentRelease,
    ImportAuthType,
    ImportPageState,
    ImportRun,
    ImportRunStatus,
    ImportSource,
    Job,
    JobStatus,
    KnowledgeWithdrawal,
    MailMessage,
    Team,
    User,
    UserRole,
    user_teams,
)
from app.services import security, webhooks
from app.services.backup import requeue_releases_for_index_rebuild
from app.workers import publication_tasks
from tests.conftest import TestingSessionLocal, add_legacy_collection, client, create_test_user, login_as


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    # /auth/login is rate-limited per client host and TestClient always
    # presents as "testclient" -- reset per test so this module's many logins
    # never push later modules over the limit (same fixture as test_portal_bulk.py).
    security.rate_limiter.reset()
    yield


def _db():
    return TestingSessionLocal()


def _team(name: str) -> Team:
    db = _db()
    try:
        value = Team(name=f'{name}-{uuid.uuid4().hex[:8]}')
        db.add(value)
        db.commit()
        db.refresh(value)
        db.expunge(value)
        return value
    finally:
        db.close()


def _collection(owner_id: str, *, read_teams: list[str] | None = None) -> Collection:
    db = _db()
    try:
        value = add_legacy_collection(
            db,
            owner_id=owner_id,
            slug=f'portal-{uuid.uuid4().hex[:12]}',
            name='Portal collection',
            read_teams=read_teams or [],
        )
        db.commit()
        db.refresh(value)
        db.expunge(value)
        return value
    finally:
        db.close()


def _job(
    owner_id: str,
    collection: Collection,
    *,
    markdown: str | None = None,
    quality: str = 'allow',
    import_run_id: str | None = None,
    mail_message_id: str | None = None,
    previous: Job | None = None,
) -> Job:
    db = _db()
    try:
        value = Job(
            previous_job_id=previous.id if previous else None,
            document_version=previous.document_version + 1 if previous else 1,
            original_filename='guide.pdf',
            upload_path='/tmp/guide.pdf',
            status=JobStatus.FINISHED,
            owner_id=owner_id,
            import_run_id=import_run_id,
            mail_message_id=mail_message_id,
            content_sha256=hashlib.sha256(b'portal-upload').hexdigest(),
            result_markdown=markdown or '---\ncollection: edited\nengine: paddleocr\nprocessed_at: now\n---\n\n# Guide\n',
            processing_info={
                'settings': {'collection_id': collection.id},
                'execution': {'quality_gate': {'grade': 'A', 'recommendation': quality}},
            },
        )
        db.add(value)
        db.commit()
        db.refresh(value)
        db.expunge(value)
        return value
    finally:
        db.close()


def _import_source(owner_id: str) -> ImportSource:
    db = _db()
    try:
        source = ImportSource(
            owner_id=owner_id,
            name='Portal Confluence',
            base_url='https://portal.example.atlassian.net',
            server_kind='cloud',
            api_base_path='/wiki/api/v2',
            auth_type=ImportAuthType.CLOUD_BASIC,
            auth_username='portal@example.com',
            credential_encrypted=security.encrypt_import_credential('portal-token'),
        )
        db.add(source)
        db.commit()
        db.refresh(source)
        db.expunge(source)
        return source
    finally:
        db.close()


def _import_page_state(source_id: str, job_id: str, *, title: str = 'Portal Page', url: str = 'https://portal.example.atlassian.net/wiki/spaces/X/pages/1') -> ImportPageState:
    db = _db()
    try:
        # Sync state lives in the space of the job it points at (ADR 0008).
        job_settings = (db.get(Job, job_id).processing_info or {}).get('settings') or {}
        page = ImportPageState(
            source_id=source_id,
            collection_id=job_settings.get('collection_id'),
            page_id=f'page-{uuid.uuid4().hex[:8]}',
            page_version=1,
            job_id=job_id,
            title=title,
            url=url,
        )
        db.add(page)
        db.commit()
        db.refresh(page)
        db.expunge(page)
        return page
    finally:
        db.close()


def _import_run(status: ImportRunStatus, *, scope_type: str = 'page', scope_value: str = 'portal-page', root_page_title: str = '', owner_id: str | None = None) -> ImportRun:
    db = _db()
    try:
        value = ImportRun(
            owner_id=owner_id,
            kind='confluence',
            scope_type=scope_type,
            scope_value=scope_value,
            root_page_title=root_page_title,
            status=status,
            options={},
            state={},
        )
        db.add(value)
        db.commit()
        db.refresh(value)
        db.expunge(value)
        return value
    finally:
        db.close()


def _configure(monkeypatch):
    monkeypatch.setattr(settings, 'portal_knowledge_base_url', 'https://knowledge.example')
    monkeypatch.setattr(settings, 'portal_knowledge_webhook_secret', 'secret')


def test_grade_c_requires_confirmation_and_preserves_quality(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda *args: None)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'quality-{suffix}', email=f'quality-{suffix}@example.com')
    collection = _collection(user.id)
    job = _job(user.id, collection, quality='block')
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.processing_info = {**stored.processing_info, 'execution': {'quality_gate': {'grade': 'C', 'recommendation': 'block'}}}
        db.commit()
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert preview['can_release'] is True
    payload = {'markdown_sha256': preview['markdown_sha256']}
    url = f'/api/v1/portal/documents/{job.id}/release'
    assert authed.post(url, json=payload).status_code == 409
    released = authed.post(url, json={**payload, 'accept_quality_warning': True})
    assert released.status_code == 202, released.text
    with _db() as db:
        event = db.get(DocumentRelease, released.json()['id']).payload
        assert event['quality_override'] is True
        assert event['quality']['grade'] == 'C'
        assert event['quality']['recommendation'] == 'block'


def test_portal_config_returns_authenticated_team_name(monkeypatch):
    team = _team('Support')
    user = create_test_user(
        username=f'portal-config-{uuid.uuid4().hex[:8]}',
        email=f'portal-config-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    response = login_as(user.username).get('/api/v1/portal/config')
    assert response.status_code == 200
    body = response.json()
    # Depends on the shared default chat provider other tests may enable;
    # its own cases live in test_portal_analysis.py.
    assert isinstance(body.pop('analysis_configured'), bool)
    assert body == {
        'publication_configured': False,
        'team_name': team.name,
        'team_names': [team.name],
        'teams': [{'id': team.id, 'name': team.name}],
    }


def test_portal_config_lists_every_team_membership_not_only_the_primary(monkeypatch):
    primary = _team('Support')
    secondary = _team('Sales')
    user = create_test_user(
        username=f'portal-config-multi-{uuid.uuid4().hex[:8]}',
        email=f'portal-config-multi-{uuid.uuid4().hex[:8]}@example.com',
        team_id=primary.id,
    )
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=user.id, team_id=secondary.id, role='member'))
        db.commit()
    response = login_as(user.username).get('/api/v1/portal/config')
    assert response.status_code == 200
    assert response.json()['team_name'] == primary.name
    assert sorted(response.json()['team_names']) == sorted([primary.name, secondary.name])


def test_portal_preview_hash_canonicalizes_authoritative_collection_and_release(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-owner-{uuid.uuid4().hex[:8]}',
        email=f'portal-owner-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    preview = authed.get(f'/api/v1/portal/documents/{job.id}')
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert 'collection: edited' not in body['markdown']
    assert f'collection: {collection.slug}' in body['markdown']
    assert body['markdown_sha256'] == hashlib.sha256(body['markdown'].encode()).hexdigest()

    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    released = authed.post(
        f'/api/v1/portal/documents/{job.id}/release',
        json={'markdown_sha256': body['markdown_sha256']},
    )
    assert released.status_code == 202, released.text
    assert released.json()['released_by'] == user.username
    release_id = released.json()['id']
    downloaded = authed.get(f'/api/v1/portal/releases/{release_id}/download')
    assert downloaded.status_code == 200
    assert downloaded.text == body['markdown']

    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', 'knowledge-test-credential')
    service_headers = {'Authorization': 'Bearer knowledge-test-credential'}
    snapshot_url = f'/api/v1/portal/releases/{release_id}/download'
    assert client.get(snapshot_url, headers=service_headers).text == body['markdown']
    assert client.get('/api/v1/collections/registry', headers=service_headers).status_code == 200
    for forbidden_url in ('/api/v1/auth/admin/users', '/api/v1/jobs', f'/api/v1/portal/documents/{job.id}'):
        assert client.get(forbidden_url, headers=service_headers).status_code == 401
    for protected_url in (snapshot_url, '/api/v1/collections/registry'):
        assert client.get(protected_url, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    # Weave-API's own ingest token opens neither the registry nor the
    # release download (only artifacts and quality signals), and neither
    # does any other caller's token.
    monkeypatch.setattr(settings, 'api_ingest_token', 'api-test-credential')
    monkeypatch.setattr(settings, 'retrieval_ingest_token', 'retrieval-test-credential')
    monkeypatch.setattr(settings, 'chat_config_service_token', 'runtime-test-credential')
    for other in ('api-test-credential', 'retrieval-test-credential', 'runtime-test-credential'):
        for protected_url in (snapshot_url, '/api/v1/collections/registry', '/api/v1/collections/registry/jobs'):
            assert client.get(protected_url, headers={'Authorization': f'Bearer {other}'}).status_code == 401
    monkeypatch.setattr(settings, 'knowledge_ingest_api_token', '')
    assert client.get('/api/v1/collections/registry', headers=service_headers).status_code == 401

    db = _db()
    try:
        db.get(Job, job.id).result_markdown = body['markdown'] + '\nEdited after approval\n'
        db.commit()
    finally:
        db.close()

    frozen_preview = authed.get(f'/api/v1/portal/documents/{job.id}')
    assert frozen_preview.status_code == 200
    assert frozen_preview.json()['markdown'] == body['markdown']
    assert frozen_preview.json()['markdown_sha256'] == body['markdown_sha256']

    db = _db()
    try:
        release = db.scalar(select(DocumentRelease).where(DocumentRelease.id == release_id))
        assert release is not None
        assert release.payload['event'] == 'document.released'
        assert release.payload['release_id'] == release_id
    finally:
        db.close()


def test_portal_collection_zip_contains_only_visible_ready_unprotected_markdown(monkeypatch):
    _configure(monkeypatch)
    team = _team('Portal export')
    owner = create_test_user(
        username=f'portal-export-owner-{uuid.uuid4().hex[:8]}',
        email=f'portal-export-owner-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    outsider = create_test_user(
        username=f'portal-export-outsider-{uuid.uuid4().hex[:8]}',
        email=f'portal-export-outsider-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(owner.id)
    frozen = _job(owner.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Frozen marker\n')
    current = _job(owner.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Current marker\n')
    protected = _job(owner.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Protected marker\n')
    contributed = _job(outsider.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Contributed marker\n')
    hidden = _job(outsider.id, _collection(outsider.id), markdown='---\nengine: paddleocr\n---\n\n# Hidden marker\n')
    pending = _job(owner.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Pending marker\n')
    other_collection = _collection(owner.id)
    other = _job(owner.id, other_collection, markdown='---\nengine: paddleocr\n---\n\n# Other marker\n')

    authed = login_as(owner.username)
    preview = authed.get(f'/api/v1/portal/documents/{frozen.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    assert authed.post(
        f'/api/v1/portal/documents/{frozen.id}/release',
        json={'markdown_sha256': preview['markdown_sha256']},
    ).status_code == 202

    db = _db()
    try:
        db.get(Job, frozen.id).original_filename = '../Handbuch.pdf'
        db.get(Job, frozen.id).result_markdown = '---\nengine: paddleocr\n---\n\n# Later edit marker\n'
        db.get(Job, current.id).original_filename = 'Handbuch.PDF'
        db.get(Job, protected.id).password_hash = 'opaque-password-hash'
        db.get(Job, pending.id).status = JobStatus.PENDING
        db.commit()
    finally:
        db.close()

    response = authed.get(f'/api/v1/portal/collections/{collection.id}/markdown.zip')
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'application/zip'
    assert response.headers['cache-control'] == 'private, no-store'
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        contents = '\n'.join(archive.read(name).decode() for name in names)
    assert len(names) == 3
    assert len({name.casefold() for name in names}) == 3
    assert all('/' not in name and '\\' not in name and name.endswith('.md') for name in names)
    assert '# Frozen marker' in contents
    assert '# Current marker' in contents
    assert '# Contributed marker' in contents
    assert 'Later edit marker' not in contents
    assert 'Protected marker' not in contents
    assert 'Hidden marker' not in contents
    assert 'Pending marker' not in contents
    assert 'Other marker' not in contents


def test_portal_collection_zip_loads_one_document_at_a_time(monkeypatch):
    from app.api import portal

    _configure(monkeypatch)
    user = _auto_user('portal-export-memory')
    collection = _collection(user.id)
    released, draft = _job(user.id, collection), _job(user.id, collection)
    with _db() as db:
        db.add(DocumentRelease(
            job_id=released.id, owner_id=user.id, markdown_snapshot='# Released', markdown_sha256='0' * 64, payload={}, status='sent',
        ))
        db.commit()
    export = portal._export_markdown
    loaded = []

    def _export(db, job, *args):
        loaded.append((job.id, '_result_markdown' in job.__dict__))
        assert [row.id for row in db.identity_map.values() if isinstance(row, Job)] == [job.id]
        return export(db, job, *args)

    monkeypatch.setattr(portal, '_export_markdown', _export)
    authed = login_as(user.username)
    url = f'/api/v1/portal/collections/{collection.id}/markdown.zip'
    assert authed.get(url).status_code == 200
    assert sorted(loaded) == sorted([(released.id, False), (draft.id, True)])
    assert [authed.get(url).status_code for _ in range(portal.EXPORTS_PER_MINUTE)][-1] == 429


@pytest.mark.parametrize('value', ['2026-06-31', '!!timestamp 31.06.2026', '!!int ""', '!!bool foo'])
def test_unreadable_frontmatter_value_blocks_only_its_own_document(value):
    owner = create_test_user(
        username=f'portal-date-owner-{uuid.uuid4().hex[:8]}', email=f'portal-date-owner-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(owner.id)
    broken = _job(owner.id, collection, markdown=f'---\nvalid_until: {value}\n---\n\n# Broken marker\n')
    _job(owner.id, collection, markdown='---\nengine: paddleocr\n---\n\n# Intact marker\n')
    authed = login_as(owner.username)

    detail = authed.get(f'/api/v1/portal/documents/{broken.id}')
    assert detail.status_code == 409 and 'frontmatter' in detail.json()['detail']
    response = authed.get(f'/api/v1/portal/collections/{collection.id}/markdown.zip')
    assert response.status_code == 200, response.text
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        contents = '\n'.join(archive.read(name).decode() for name in archive.namelist())
    assert '# Broken marker' in contents and '# Intact marker' in contents


def test_portal_collection_zip_hides_foreign_collection_and_rejects_empty_export():
    owner = create_test_user(
        username=f'portal-empty-owner-{uuid.uuid4().hex[:8]}',
        email=f'portal-empty-owner-{uuid.uuid4().hex[:8]}@example.com',
    )
    outsider = create_test_user(
        username=f'portal-empty-outsider-{uuid.uuid4().hex[:8]}',
        email=f'portal-empty-outsider-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(owner.id)
    assert login_as(outsider.username).get(
        f'/api/v1/portal/collections/{collection.id}/markdown.zip'
    ).status_code == 404
    empty = login_as(owner.username).get(f'/api/v1/portal/collections/{collection.id}/markdown.zip')
    assert empty.status_code == 404


def test_portal_release_normalizes_unquoted_yaml_datetime_before_json_persistence(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-date-{uuid.uuid4().hex[:8]}', email=f'portal-date-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(
        user.id,
        collection,
        markdown='---\nprocessed_at: 2026-09-01T12:00:00Z\nnested:\n  happened: 2026-09-01\nengine: paddleocr\n---\n\n# Date\n',
    )
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}')
    assert preview.status_code == 200, preview.text
    preview_markdown = preview.json()['markdown']
    frontmatter_end = preview_markdown.find('\n---\n', 4)
    preview_frontmatter = yaml.safe_load(preview_markdown[4:frontmatter_end + 1])
    assert preview_frontmatter['processed_at'] == '2026-09-01T12:00:00+00:00'
    assert isinstance(preview_frontmatter['processed_at'], str)
    assert preview_frontmatter['nested']['happened'] == '2026-09-01'
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    released = authed.post(
        f'/api/v1/portal/documents/{job.id}/release',
        json={'markdown_sha256': preview.json()['markdown_sha256']},
    )
    assert released.status_code == 202, released.text
    db = _db()
    try:
        release = db.get(DocumentRelease, released.json()['id'])
        assert release.payload['frontmatter']['processed_at'] == '2026-09-01T12:00:00+00:00'
        assert release.payload['frontmatter']['nested']['happened'] == '2026-09-01'
    finally:
        db.close()


def test_portal_release_rejects_non_json_yaml_shape(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-yaml-{uuid.uuid4().hex[:8]}', email=f'portal-yaml-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection, markdown='---\nvalues: !!set {one: null}\nengine: paddleocr\n---\n\n# Shape\n')
    authed = login_as(user.username)
    response = authed.get(f'/api/v1/portal/documents/{job.id}')
    assert response.status_code == 409


def test_portal_release_requires_control_and_stale_preview_is_rejected(monkeypatch):
    _configure(monkeypatch)
    team = _team('Portal shared')
    owner = create_test_user(
        username=f'portal-owner-{uuid.uuid4().hex[:8]}', email=f'portal-owner-{uuid.uuid4().hex[:8]}@example.com', team_id=team.id
    )
    teammate = create_test_user(
        username=f'portal-teammate-{uuid.uuid4().hex[:8]}', email=f'portal-teammate-{uuid.uuid4().hex[:8]}@example.com', team_id=team.id
    )
    # Keep this negative case explicit: a missing row for the legacy primary
    # team is now treated as the historical default member role.
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=teammate.id, team_id=team.id, role='reader'))
        db.commit()
    collection = _collection(owner.id)
    job = _job(owner.id, collection)
    owner_client = login_as(owner.username)
    preview = owner_client.get(f'/api/v1/portal/documents/{job.id}').json()

    denied = login_as(teammate.username).post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    )
    # A reader of the space doesn't even see its documents (ADR 0008).
    assert denied.status_code == 404

    db = _db()
    try:
        db.get(Job, job.id).result_markdown += 'changed\n'
        db.commit()
    finally:
        db.close()
    stale = owner_client.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    )
    assert stale.status_code == 409


def test_portal_release_waits_for_import_run_finalization(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-import-gate-{uuid.uuid4().hex[:8]}',
        email=f'portal-import-gate-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    clients = login_as(user.username)
    jobs: dict[ImportRunStatus, Job] = {}
    for run_status in (ImportRunStatus.RUNNING, ImportRunStatus.CANCELLED, ImportRunStatus.FAILED, ImportRunStatus.FINISHED):
        run = _import_run(run_status)
        jobs[run_status] = _job(user.id, collection, import_run_id=run.id)

    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    for run_status, job in jobs.items():
        preview = clients.get(f'/api/v1/portal/documents/{job.id}')
        assert preview.status_code == 200, preview.text
        assert preview.json()['can_release'] is (run_status == ImportRunStatus.FINISHED)
        response = clients.post(
            f'/api/v1/portal/documents/{job.id}/release',
            json={'markdown_sha256': preview.json()['markdown_sha256']},
        )
        assert response.status_code == (202 if run_status == ImportRunStatus.FINISHED else 409), response.text

    listed = clients.get('/api/v1/portal/documents', params={'limit': 20})
    assert listed.status_code == 200, listed.text
    by_id = {item['id']: item for item in listed.json()['items']}
    assert all(by_id[job.id]['can_release'] is (run_status == ImportRunStatus.FINISHED) for run_status, job in jobs.items())


def test_collection_upload_and_start_require_collection_control(monkeypatch):
    _configure(monkeypatch)
    team = _team('Portal collection control')
    owner = create_test_user(
        username=f'portal-collection-owner-{uuid.uuid4().hex[:8]}',
        email=f'portal-collection-owner-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    teammate = create_test_user(
        username=f'portal-collection-teammate-{uuid.uuid4().hex[:8]}',
        email=f'portal-collection-teammate-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    # This test covers an explicitly read-only membership. A legacy
    # ``users.team_id`` without a corresponding row is covered separately by
    # the collection compatibility regressions and remains an implicit member.
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=teammate.id, team_id=team.id, role='reader'))
        db.commit()
    admin = create_test_user(
        username=f'portal-collection-admin-{uuid.uuid4().hex[:8]}',
        email=f'portal-collection-admin-{uuid.uuid4().hex[:8]}@example.com',
        role=UserRole.ADMIN,
    )
    collection = _collection(owner.id)
    teammate_client = login_as(teammate.username)
    assert teammate_client.get(f'/api/v1/collections/{collection.id}').json()['can_manage'] is False
    assert login_as(owner.username).get(f'/api/v1/collections/{collection.id}').json()['can_manage'] is True
    assert login_as(admin.username).get(f'/api/v1/collections/{collection.id}').json()['can_manage'] is True
    teammate_client = login_as(teammate.username)
    denied_upload = teammate_client.post(
        f'/api/v1/collections/{collection.id}/upload',
        files={'file': ('teammate.pdf', b'%PDF-teammate', 'application/pdf')},
    )
    assert denied_upload.status_code == 403
    denied_start = teammate_client.post(
        f'/api/v1/collections/{collection.id}/start',
        json={'profile_id': 'ppocrv6_tiny'},
    )
    assert denied_start.status_code == 403

    db = _db()
    try:
        assert db.query(Job).filter(Job.owner_id == teammate.id).count() == 0
    finally:
        db.close()

    owner_client = login_as(owner.username)
    created = owner_client.post(
        f'/api/v1/collections/{collection.id}/upload',
        files={'file': ('owner.pdf', b'%PDF-owner', 'application/pdf')},
    )
    assert created.status_code == 200, created.text
    process_calls: list[str] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda job_id, *args: process_calls.append(job_id))
    started = login_as(admin.username).post(
        f'/api/v1/collections/{collection.id}/start',
        json={'profile_id': 'ppocrv6_tiny'},
    )
    assert started.status_code == 200, started.text
    assert started.json()['started_jobs'] == 1
    assert process_calls == [created.json()['job_id']]


def test_issued_release_blocks_save_restart_and_is_skipped_by_collection_start(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-immutable-{uuid.uuid4().hex[:8]}',
        email=f'portal-immutable-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    released = authed.post(
        f'/api/v1/portal/documents/{job.id}/release',
        json={'markdown_sha256': preview['markdown_sha256']},
    )
    assert released.status_code == 202, released.text

    saved = authed.put(
        f'/api/v1/jobs/{job.id}/save',
        json={'markdown': preview['markdown'] + '\nchanged\n'},
    )
    assert saved.status_code == 409, saved.text
    restarted = authed.post(f'/api/v1/jobs/{job.id}/restart', json={})
    assert restarted.status_code == 409, restarted.text
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.processing_info = {**stored.processing_info, 'settings': {
            **stored.processing_info['settings'], 'profile_id': 'ppocrv6_small',
        }}
        db.commit()
    lower = authed.post(f'/api/v1/jobs/{job.id}/retry-lower-profile')
    assert lower.status_code == 409, lower.text

    # A collection start skips the released version (and imported pages)
    # instead of refusing to process newly added files.
    new_file = _job(user.id, collection)
    finished, failed = _job(user.id, collection), _job(user.id, collection)
    import_page = _job(user.id, collection)
    with _db() as db:
        db.get(Job, new_file.id).status = JobStatus.PENDING
        db.get(Job, failed.id).status = JobStatus.FAILED
        stored = db.get(Job, import_page.id)
        stored.processing_info = {**stored.processing_info, 'settings': {
            **stored.processing_info['settings'], 'mode': 'import',
        }}
        db.commit()
    process_calls: list[str] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda job_id, *args: process_calls.append(job_id))
    started = authed.post(
        f'/api/v1/collections/{collection.id}/start',
        json={'profile_id': 'ppocrv6_tiny'},
    )
    assert started.status_code == 200, started.text
    assert started.json()['started_jobs'] == 1
    assert started.json()['skipped_released_jobs'] == 1
    assert started.json()['skipped_import_jobs'] == 1
    assert started.json()['skipped_processed_jobs'] == 2
    assert process_calls == [new_file.id]
    with _db() as db:
        assert db.get(Job, new_file.id).processing_info['settings']['profile_id'] == 'ppocrv6_tiny'
        for untouched in (finished, failed):
            assert db.get(Job, untouched.id).processing_info == untouched.processing_info
    folder = authed.post('/api/v1/folders/inbox/restart')
    assert folder.status_code == 200, folder.text
    assert folder.json()['skipped_released_jobs'] == 1
    assert folder.json()['skipped_import_jobs'] == 1
    assert job.id not in process_calls[1:]
    with _db() as db:
        assert db.get(Job, job.id).result_markdown == job.result_markdown


def test_portal_review_only_filters_finished_unreleased_and_paginates(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-review-{uuid.uuid4().hex[:8]}', email=f'portal-review-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    released_job = _job(user.id, collection)
    blocked_job = _job(user.id, collection, quality='block')
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{released_job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    assert authed.post(
        f'/api/v1/portal/documents/{released_job.id}/release',
        json={'markdown_sha256': preview['markdown_sha256']},
    ).status_code == 202

    response = authed.get('/api/v1/portal/documents', params={'review_only': 'true', 'limit': 1})
    assert response.status_code == 200
    assert response.json()['total'] == 1
    assert response.json()['items'][0]['id'] == blocked_job.id
    assert response.json()['items'][0]['can_release'] is False


def test_portal_documents_quality_grade_filter(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-grade-{uuid.uuid4().hex[:8]}', email=f'portal-grade-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    graded_job = _job(user.id, collection)
    ungraded_job = _job(user.id, collection)
    db = _db()
    try:
        row = db.get(Job, ungraded_job.id)
        row.processing_info = {**row.processing_info, 'execution': {}}
        db.add(row)
        db.commit()
    finally:
        db.close()
    authed = login_as(user.username)

    response = authed.get('/api/v1/portal/documents', params={'quality_grade': 'a'})
    assert response.status_code == 200
    assert {item['id'] for item in response.json()['items']} == {graded_job.id}

    response = authed.get('/api/v1/portal/documents', params={'quality_grade': 'none'})
    assert response.status_code == 200
    assert {item['id'] for item in response.json()['items']} == {ungraded_job.id}


def test_portal_documents_import_scope_filter(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-scope-{uuid.uuid4().hex[:8]}', email=f'portal-scope-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    space_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='DOCS', root_page_title='Handbuch')
    other_space_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='HR', root_page_title='HR-Wiki')
    space_job = _job(user.id, collection, import_run_id=space_run.id)
    other_space_job = _job(user.id, collection, import_run_id=other_space_run.id)
    upload_job = _job(user.id, collection)
    authed = login_as(user.username)

    response = authed.get('/api/v1/portal/documents', params={'import_scope': 'space:DOCS'})
    assert response.status_code == 200
    assert {item['id'] for item in response.json()['items']} == {space_job.id}

    response = authed.get('/api/v1/portal/documents', params={'import_scope': 'none'})
    assert response.status_code == 200
    assert {item['id'] for item in response.json()['items']} == {upload_job.id}

    response = authed.get('/api/v1/portal/documents')
    assert response.status_code == 200
    assert {item['id'] for item in response.json()['items']} == {space_job.id, other_space_job.id, upload_job.id}

    for invalid in ('bogus', 'space:', ':DOCS'):
        response = authed.get('/api/v1/portal/documents', params={'import_scope': invalid})
        assert response.status_code == 422, invalid


def test_portal_import_scopes_lists_distinct_scopes_and_respects_visibility(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    owner = create_test_user(username=f'portal-scopes-owner-{suffix}', email=f'portal-scopes-owner-{suffix}@example.com')
    outsider = create_test_user(username=f'portal-scopes-outsider-{suffix}', email=f'portal-scopes-outsider-{suffix}@example.com')
    collection = _collection(owner.id)
    docs_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='DOCS', root_page_title='Handbuch', owner_id=owner.id)
    docs_rerun = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='DOCS', root_page_title='Handbuch', owner_id=owner.id)
    hr_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='HR', root_page_title='')
    _job(owner.id, collection, import_run_id=docs_run.id)
    _job(owner.id, collection, import_run_id=docs_rerun.id)
    _job(owner.id, collection, import_run_id=hr_run.id)
    _job(owner.id, collection)

    authed = login_as(owner.username)
    response = authed.get(f'/api/v1/portal/collections/{collection.id}/import-scopes')
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['other_count'] == 1
    by_value = {item['value']: item for item in body['items']}
    # latest_run_id is the newest run of the scope; can_edit follows _can_edit_run (owner + finished)
    assert by_value['space:DOCS'] == {'value': 'space:DOCS', 'scope_type': 'space', 'scope_value': 'DOCS', 'label': 'Handbuch', 'count': 2, 'latest_run_id': docs_rerun.id, 'edit_run_id': docs_rerun.id, 'can_edit': True}
    # A legacy run without an owner is not editable by a non-admin.
    assert by_value['space:HR'] == {'value': 'space:HR', 'scope_type': 'space', 'scope_value': 'HR', 'label': 'HR', 'count': 1, 'latest_run_id': hr_run.id, 'edit_run_id': None, 'can_edit': False}
    # sorted by label
    assert [item['value'] for item in body['items']] == ['space:DOCS', 'space:HR']

    # A caller without visibility into the collection at all gets a 404.
    other_authed = login_as(outsider.username)
    assert other_authed.get(f'/api/v1/portal/collections/{collection.id}/import-scopes').status_code == 404


def test_portal_import_scopes_can_edit_follows_latest_run_state(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    owner = create_test_user(username=f'portal-scopes-edit-{suffix}', email=f'portal-scopes-edit-{suffix}@example.com')
    collection = _collection(owner.id)
    finished = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='DOCS', root_page_title='Handbuch', owner_id=owner.id)
    running = _import_run(ImportRunStatus.RUNNING, scope_type='space', scope_value='DOCS', root_page_title='Handbuch', owner_id=owner.id)
    _job(owner.id, collection, import_run_id=finished.id)
    _job(owner.id, collection, import_run_id=running.id)

    authed = login_as(owner.username)
    (item,) = authed.get(f'/api/v1/portal/collections/{collection.id}/import-scopes').json()['items']
    # The newest run is still running, so it cannot be edited/restarted yet.
    assert item['latest_run_id'] == running.id
    assert item['can_edit'] is False
    assert item['edit_run_id'] is None


def test_portal_import_scopes_edit_link_never_points_at_someone_elses_newer_run(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    team = _team('scope-editors')
    anna = create_test_user(username=f'portal-scopes-anna-{suffix}', email=f'portal-scopes-anna-{suffix}@example.com', team_id=team.id)
    bert = create_test_user(username=f'portal-scopes-bert-{suffix}', email=f'portal-scopes-bert-{suffix}@example.com', team_id=team.id)
    collection = _collection(anna.id, read_teams=[team.name])
    anna_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='HR', root_page_title='HR', owner_id=anna.id)
    bert_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='HR', root_page_title='HR', owner_id=bert.id)
    _job(anna.id, collection, import_run_id=anna_run.id)
    _job(bert.id, collection, import_run_id=bert_run.id)

    (anna_item,) = login_as(anna.username).get(f'/api/v1/portal/collections/{collection.id}/import-scopes').json()['items']
    # Both imports count under one scope; Anna edits her own import, not Bert's newer one.
    assert (anna_item['count'], anna_item['latest_run_id']) == (2, bert_run.id)
    assert (anna_item['edit_run_id'], anna_item['can_edit']) == (anna_run.id, True)
    (bert_item,) = login_as(bert.username).get(f'/api/v1/portal/collections/{collection.id}/import-scopes').json()['items']
    assert (bert_item['edit_run_id'], bert_item['can_edit']) == (bert_run.id, True)


def test_portal_import_scopes_hidden_for_reader_without_job_visibility(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    team = _team('shared-scopes')
    owner = create_test_user(username=f'portal-scopes-owner2-{suffix}', email=f'portal-scopes-owner2-{suffix}@example.com')
    reader = create_test_user(username=f'portal-scopes-reader-{suffix}', email=f'portal-scopes-reader-{suffix}@example.com', team_id=team.id)
    with _db() as db:
        from app.models.models import user_teams
        db.execute(user_teams.insert().values(user_id=reader.id, team_id=team.id, role='reader'))
        db.commit()
    collection = _collection(owner.id, read_teams=[team.name])
    docs_run = _import_run(ImportRunStatus.FINISHED, scope_type='space', scope_value='DOCS', root_page_title='Handbuch')
    _job(owner.id, collection, import_run_id=docs_run.id)

    reader_authed = login_as(reader.username)
    # The reader can see the collection itself, but not its documents --
    # same rule the import-scopes endpoint must honour (ADR 0008).
    assert reader_authed.get(f'/api/v1/collections/{collection.id}').status_code == 200
    response = reader_authed.get(f'/api/v1/portal/collections/{collection.id}/import-scopes')
    assert response.status_code == 200, response.text
    assert response.json() == {'items': [], 'other_count': 0}


def test_portal_document_detail_quality_and_missing_reason(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-quality-{uuid.uuid4().hex[:8]}', email=f'portal-quality-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    graded_job = _job(user.id, collection)
    ungraded_job = _job(user.id, collection)
    db = _db()
    try:
        row = db.get(Job, ungraded_job.id)
        row.processing_info = {**row.processing_info, 'execution': {}}
        db.add(row)
        db.commit()
    finally:
        db.close()
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{graded_job.id}').json()
    assert detail['quality']['grade'] == 'A'
    assert detail['quality']['recommendation'] == 'allow'
    assert detail['quality_missing_reason'] is None

    detail = authed.get(f'/api/v1/portal/documents/{ungraded_job.id}').json()
    assert detail['quality'] is None
    assert detail['quality_missing_reason'] == 'legacy'


def test_portal_document_detail_missing_reason_import_without_gate(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-quality-import-{uuid.uuid4().hex[:8]}',
        email=f'portal-quality-import-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    run = _import_run(ImportRunStatus.FINISHED)
    job = _job(user.id, collection, import_run_id=run.id)
    db = _db()
    try:
        row = db.get(Job, job.id)
        row.processing_info = {**row.processing_info, 'execution': {}}
        db.add(row)
        db.commit()
    finally:
        db.close()
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert detail['quality'] is None
    assert detail['quality_missing_reason'] == 'import_without_gate'


def test_portal_document_detail_missing_reason_not_finished_and_failed(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-quality-status-{uuid.uuid4().hex[:8]}',
        email=f'portal-quality-status-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    pending_job = _job(user.id, collection)
    failed_job = _job(user.id, collection)
    db = _db()
    try:
        pending_row = db.get(Job, pending_job.id)
        pending_row.status = JobStatus.PENDING
        pending_row.processing_info = {**pending_row.processing_info, 'execution': {}}
        failed_row = db.get(Job, failed_job.id)
        failed_row.status = JobStatus.FAILED
        failed_row.processing_info = {**failed_row.processing_info, 'execution': {}}
        db.add(pending_row)
        db.add(failed_row)
        db.commit()
    finally:
        db.close()
    authed = login_as(user.username)

    pending_detail = authed.get(f'/api/v1/portal/documents/{pending_job.id}').json()
    assert pending_detail['quality'] is None
    assert pending_detail['quality_missing_reason'] == 'not_finished'

    failed_detail = authed.get(f'/api/v1/portal/documents/{failed_job.id}').json()
    assert failed_detail['quality'] is None
    assert failed_detail['quality_missing_reason'] == 'failed'


def test_portal_retry_handles_sqlite_naive_lease_timestamp(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-lease-{uuid.uuid4().hex[:8]}', email=f'portal-lease-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    release = authed.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    ).json()

    db = _db()
    try:
        row = db.get(DocumentRelease, release['id'])
        row.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()
    retried = authed.post(f"/api/v1/portal/releases/{release['id']}/retry")
    assert retried.status_code == 200, retried.text


def test_any_space_member_may_retry_a_failed_delivery(monkeypatch):
    """ADR 0008: members release, so they also retry a failed delivery of a
    document another member released; readers may not."""
    from app.models.models import CollectionGrant, CollectionRole

    _configure(monkeypatch)
    releaser = create_test_user(
        username=f'portal-retry-a-{uuid.uuid4().hex[:8]}', email=f'portal-retry-a-{uuid.uuid4().hex[:8]}@example.com'
    )
    member = create_test_user(
        username=f'portal-retry-b-{uuid.uuid4().hex[:8]}', email=f'portal-retry-b-{uuid.uuid4().hex[:8]}@example.com'
    )
    reader = create_test_user(
        username=f'portal-retry-r-{uuid.uuid4().hex[:8]}', email=f'portal-retry-r-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(releaser.id)
    with _db() as db:
        db.add(CollectionGrant(collection_id=collection.id, user_id=member.id, role=CollectionRole.MEMBER))
        db.add(CollectionGrant(collection_id=collection.id, user_id=reader.id, role=CollectionRole.READER))
        db.commit()
    job = _job(releaser.id, collection)
    releaser_client = login_as(releaser.username)
    preview = releaser_client.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    release = releaser_client.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    ).json()
    with _db() as db:
        db.get(DocumentRelease, release['id']).status = 'failed'
        db.commit()

    assert login_as(reader.username).post(f"/api/v1/portal/releases/{release['id']}/retry").status_code in (403, 404)
    retried = login_as(member.username).post(f"/api/v1/portal/releases/{release['id']}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()['status'] == 'pending'


def test_portal_reindex_document_sets_reindex_flag_and_requeues_sent_release(monkeypatch):
    """'Neu indizieren' is a regular action, unlike retry: it must accept an
    already-'sent' release (not just pending/failed) and force Knowledge's
    reindex flag so an already-indexed document is replaced, not skipped."""
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-reindex-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    released = authed.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    ).json()
    with _db() as db:
        row = db.get(DocumentRelease, released['id'])
        row.status = 'sent'
        row.attempts = 3
        db.commit()

    reindexed = authed.post(f'/api/v1/portal/documents/{job.id}/reindex')
    assert reindexed.status_code == 200, reindexed.text
    assert reindexed.json()['status'] == 'pending'
    with _db() as db:
        row = db.get(DocumentRelease, released['id'])
        assert row.status == 'pending'
        assert row.attempts == 0
        assert row.payload['reindex'] is True


def test_portal_reindex_document_refuses_withdrawn_document(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-reindex-wd-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-wd-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']})
    with _db() as db:
        db.add(KnowledgeWithdrawal(job_id=job.id, status='sent'))
        db.commit()

    reindexed = authed.post(f'/api/v1/portal/documents/{job.id}/reindex')
    assert reindexed.status_code == 409, reindexed.text


def test_portal_reindex_document_requires_an_existing_release(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-reindex-none-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-none-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    reindexed = authed.post(f'/api/v1/portal/documents/{job.id}/reindex')
    assert reindexed.status_code == 409, reindexed.text


def test_portal_reindex_document_requires_control(monkeypatch):
    """Mirrors test_portal_release_requires_control_and_stale_preview_is_rejected:
    a user who is neither the job owner, an admin, nor a collection manager
    must be refused, exercising the endpoint's own _job_is_controlled gate."""
    _configure(monkeypatch)
    team = _team('Portal reindex shared')
    owner = create_test_user(
        username=f'portal-reindex-owner2-{uuid.uuid4().hex[:8]}',
        email=f'portal-reindex-owner2-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    teammate = create_test_user(
        username=f'portal-reindex-teammate-{uuid.uuid4().hex[:8]}',
        email=f'portal-reindex-teammate-{uuid.uuid4().hex[:8]}@example.com',
        team_id=team.id,
    )
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=teammate.id, team_id=team.id, role='reader'))
        db.commit()
    collection = _collection(owner.id)
    job = _job(owner.id, collection)
    owner_client = login_as(owner.username)
    preview = owner_client.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    owner_client.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']})

    denied = login_as(teammate.username).post(f'/api/v1/portal/documents/{job.id}/reindex')
    # A reader of the space doesn't even see its documents (ADR 0008).
    assert denied.status_code == 404, denied.text


def test_portal_reindex_collection_requeues_every_non_withdrawn_release(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    user = create_test_user(
        username=f'portal-reindex-col-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-col-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    authed = login_as(user.username)

    kept_job = _job(user.id, collection)
    withdrawn_job = _job(user.id, collection)
    release_ids = {}
    for job in (kept_job, withdrawn_job):
        preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
        released = authed.post(
            f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
        ).json()
        release_ids[job.id] = released['id']
    with _db() as db:
        db.add(KnowledgeWithdrawal(job_id=withdrawn_job.id, status='sent'))
        for release_id in release_ids.values():
            db.get(DocumentRelease, release_id).status = 'sent'
        db.commit()

    response = authed.post(f'/api/v1/portal/collections/{collection.id}/reindex')
    assert response.status_code == 200, response.text
    assert response.json() == {'requeued': 1}
    with _db() as db:
        kept = db.get(DocumentRelease, release_ids[kept_job.id])
        assert kept.status == 'pending'
        assert kept.payload['reindex'] is True
        withdrawn = db.get(DocumentRelease, release_ids[withdrawn_job.id])
        assert withdrawn.status == 'sent'
        assert 'reindex' not in withdrawn.payload


def test_portal_reindex_collection_requires_manage_permission(monkeypatch):
    _configure(monkeypatch)
    owner = create_test_user(
        username=f'portal-reindex-owner-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-owner-{uuid.uuid4().hex[:8]}@example.com'
    )
    outsider = create_test_user(
        username=f'portal-reindex-outsider-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-outsider-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(owner.id)
    response = login_as(outsider.username).post(f'/api/v1/portal/collections/{collection.id}/reindex')
    assert response.status_code == 403, response.text


def test_portal_reindex_collection_has_its_own_small_rate_limit(monkeypatch):
    # Each reindex re-queues every release of the space.
    from app.api import portal

    _configure(monkeypatch)
    delivered: list[str] = []
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', delivered.append)
    user = create_test_user(
        username=f'portal-reindex-rl-{uuid.uuid4().hex[:8]}', email=f'portal-reindex-rl-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    authed = login_as(user.username)
    url = f'/api/v1/portal/collections/{collection.id}/reindex'
    for _ in range(portal._COLLECTION_REINDEX_PER_MINUTE):
        assert authed.post(url).status_code == 200
    response = authed.post(url)
    assert response.status_code == 429, response.text


def test_issued_release_blocks_job_deletion_with_conflict(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-delete-{uuid.uuid4().hex[:8]}', email=f'portal-delete-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    assert authed.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    ).status_code == 202
    deleted = authed.delete(f'/api/v1/jobs/{job.id}')
    assert deleted.status_code == 409, deleted.text


def test_failed_release_delivery_can_be_reconciled_and_download_stays_snapshot(monkeypatch):
    _configure(monkeypatch)
    user = create_test_user(
        username=f'portal-worker-{uuid.uuid4().hex[:8]}', email=f'portal-worker-{uuid.uuid4().hex[:8]}@example.com'
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)
    preview = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    response = authed.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': preview['markdown_sha256']}
    )
    release_id = response.json()['id']
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', lambda *args, **kwargs: (503, 'temporary'))
    monkeypatch.setattr(publication_tasks.celery_app, 'send_task', lambda *args, **kwargs: None)
    publication_tasks.deliver_release.run(release_id)
    db = _db()
    try:
        release = db.get(DocumentRelease, release_id)
        assert release.status == 'pending'
        assert release.attempts == 1
    finally:
        db.close()

    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', lambda *args, **kwargs: (204, None))
    db = _db()
    try:
        db.get(DocumentRelease, release_id).next_attempt_at = datetime.now(timezone.utc)
        db.commit()
    finally:
        db.close()
    publication_tasks.deliver_release.run(release_id)
    db = _db()
    try:
        assert db.get(DocumentRelease, release_id).status == 'sent'
    finally:
        db.close()


def _where(source: dict) -> dict:
    """The origin part of a portal source, without the provenance fields."""
    return {key: source[key] for key in ('kind', 'label', 'path', 'url')}


def test_portal_document_source_reflects_upload_folder(monkeypatch):
    user = create_test_user(
        username=f'portal-source-{uuid.uuid4().hex[:8]}',
        email=f'portal-source-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.processing_info = {
            **stored.processing_info,
            'settings': {**stored.processing_info['settings'], 'folder': 'Kunden', 'subfolder': 'Vertraege'},
        }
        db.commit()
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert _where(detail['source']) == {'kind': 'upload', 'label': 'Hochgeladen', 'path': 'Kunden/Vertraege', 'url': None}
    # Provenance: who uploaded it and when; no portal edit yet.
    assert detail['source']['uploaded_by'] == user.username
    assert detail['source']['uploaded_at'] is not None
    assert detail['source']['edited_by'] is None and detail['source']['edited_at'] is None

    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    item = next(item for item in listing['items'] if item['id'] == job.id)
    assert item['source']['kind'] == 'upload'
    assert item['source']['path'] == 'Kunden/Vertraege'


def test_portal_document_list_names_failure_reason():
    user = create_test_user(
        username=f'portal-failed-{uuid.uuid4().hex[:8]}',
        email=f'portal-failed-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    failed = _job(user.id, collection)
    finished = _job(user.id, collection)
    with _db() as db:
        row = db.get(Job, failed.id)
        row.status = JobStatus.FAILED
        row.error_message = 'OCR failed:\n  page 3 could not be read ' + 'x' * 400
        db.get(Job, finished.id).error_message = 'stale warning'
        db.commit()
    authed = login_as(user.username)

    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    items = {item['id']: item for item in listing['items']}
    reason = items[failed.id]['error_message']
    assert reason.startswith('OCR failed: page 3 could not be read x')
    assert len(reason) == 300 and reason.endswith('…')
    # Only a failed document carries a reason.
    assert items[finished.id]['error_message'] is None


def test_portal_document_source_hides_inbox_fallback(monkeypatch):
    # A portal upload has no folder: its storage fallback 'inbox' is no origin.
    user = create_test_user(
        username=f'portal-inbox-{uuid.uuid4().hex[:8]}',
        email=f'portal-inbox-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    job = _job(user.id, collection)
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert _where(detail['source']) == {'kind': 'upload', 'label': 'Hochgeladen', 'path': None, 'url': None}
    assert detail['source']['uploaded_by'] == user.username
    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    item = next(item for item in listing['items'] if item['id'] == job.id)
    assert item['source']['path'] is None
    assert item['source']['uploaded_by'] == user.username


def test_portal_document_source_reflects_confluence_page(monkeypatch):
    user = create_test_user(
        username=f'portal-confluence-{uuid.uuid4().hex[:8]}',
        email=f'portal-confluence-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    run = _import_run(ImportRunStatus.FINISHED)
    job = _job(user.id, collection, import_run_id=run.id)
    source = _import_source(user.id)
    page = _import_page_state(source.id, job.id, title='Betriebshandbuch', url='https://portal.example.atlassian.net/wiki/spaces/X/pages/42')
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert _where(detail['source']) == {'kind': 'confluence', 'label': 'Betriebshandbuch', 'path': None, 'url': page.url}

    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    item = next(item for item in listing['items'] if item['id'] == job.id)
    assert _where(item['source']) == {'kind': 'confluence', 'label': 'Betriebshandbuch', 'path': None, 'url': page.url}
    assert item['source']['uploaded_by'] == user.username


def test_portal_document_source_reflects_mail_attachment(monkeypatch):
    user = create_test_user(
        username=f'portal-mail-{uuid.uuid4().hex[:8]}',
        email=f'portal-mail-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    db = _db()
    try:
        mail = MailMessage(
            owner_id=user.id,
            content_sha256=hashlib.sha256(b'portal-mail').hexdigest(),
            subject='Rechnung 2026',
            from_address='buchhaltung@example.com',
            raw_content=b'raw',
            raw_size_bytes=3,
        )
        db.add(mail)
        db.commit()
        db.refresh(mail)
        mail_id = mail.id
    finally:
        db.close()
    job = _job(user.id, collection, mail_message_id=mail_id)
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert _where(detail['source']) == {
        'kind': 'mail',
        'label': 'Rechnung 2026 (buchhaltung@example.com)',
        'path': None,
        'url': None,
    }

    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    item = next(item for item in listing['items'] if item['id'] == job.id)
    assert item['source']['kind'] == 'mail'


def test_portal_document_source_confluence_job_without_page_state_is_not_upload(monkeypatch):
    """A Job superseded by a Confluence refresh loses its ImportPageState row
    (job_id there points at the newest import) but must not be reported as a
    plain upload -- see the source-of-truth regression this guards."""
    user = create_test_user(
        username=f'portal-stale-{uuid.uuid4().hex[:8]}',
        email=f'portal-stale-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    run = _import_run(ImportRunStatus.FINISHED)
    job = _job(user.id, collection, import_run_id=run.id)
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.processing_info = {
            **stored.processing_info,
            'settings': {
                **stored.processing_info['settings'],
                'import': {'source_page_id': '1', 'source_page_version': 1, 'source_url': 'https://portal.example.atlassian.net/wiki/spaces/X/pages/99'},
            },
        }
        db.commit()
    # No ImportPageState row is created for this job -- it was overwritten
    # to point at a newer job by a subsequent refresh/re-import.
    authed = login_as(user.username)

    detail = authed.get(f'/api/v1/portal/documents/{job.id}').json()
    assert detail['source']['kind'] != 'upload'
    assert detail['source']['kind'] == 'confluence'
    assert detail['source']['url'] == 'https://portal.example.atlassian.net/wiki/spaces/X/pages/99'

    listing = authed.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    item = next(item for item in listing['items'] if item['id'] == job.id)
    assert item['source']['kind'] != 'upload'


def test_portal_documents_search_source_failed_and_released_by_me_filters(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'portal-filters-{suffix}', email=f'portal-filters-{suffix}@example.com')
    other = create_test_user(username=f'portal-filters-other-{suffix}', email=f'portal-filters-other-{suffix}@example.com')
    collection = _collection(user.id)
    run = _import_run(ImportRunStatus.FINISHED)
    upload = _job(user.id, collection)
    confluence = _job(user.id, collection, import_run_id=run.id)
    failed = _job(user.id, collection)
    mine = _job(user.id, collection)
    theirs = _job(user.id, collection)
    source = _import_source(user.id)
    _import_page_state(source.id, confluence.id, title='Reisekosten-Richtlinie.md')
    with _db() as db:
        db.get(Job, upload.id).original_filename = 'Handbuch_100%.pdf'
        db.get(Job, failed.id).status = JobStatus.FAILED
        for job, owner in ((mine, user), (theirs, other)):
            db.add(DocumentRelease(job_id=job.id, owner_id=owner.id, markdown_snapshot='# x', markdown_sha256='0' * 64, payload={}, status='sent'))
        db.commit()
    authed = login_as(user.username)

    def ids(**params):
        response = authed.get('/api/v1/portal/documents', params=params)
        assert response.status_code == 200, response.text
        assert response.json()['total'] == len(response.json()['items'])
        return {item['id'] for item in response.json()['items']}

    assert ids(q='handbuch_100%') == {upload.id}
    assert ids(q='reisekosten') == {confluence.id}
    assert ids(q='100_') == set()
    assert ids(source='confluence') == {confluence.id}
    assert ids(source='upload') == {upload.id, failed.id, mine.id, theirs.id}
    assert ids(review_state='failed') == {failed.id}
    assert ids(released_by_me='true') == {mine.id}
    assert ids(review_state='in_chat') == {mine.id, theirs.id}
    assert authed.get('/api/v1/portal/documents', params={'source': 'fax'}).status_code == 422


def test_portal_stats_counts_spaces_review_wait_and_weekly_releases(monkeypatch):
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'portal-stats-{suffix}', email=f'portal-stats-{suffix}@example.com')
    outsider = create_test_user(username=f'portal-stats-out-{suffix}', email=f'portal-stats-out-{suffix}@example.com')
    collection = _collection(user.id)
    waiting_old = _job(user.id, collection)
    _job(user.id, collection)
    released = _job(user.id, collection)
    failed = _job(user.id, collection)
    now = datetime.now(timezone.utc)
    with _db() as db:
        db.get(Job, waiting_old.id).updated_at = now - timedelta(hours=50)
        db.get(Job, failed.id).status = JobStatus.FAILED
        db.add(DocumentRelease(job_id=released.id, owner_id=user.id, markdown_snapshot='# x', markdown_sha256='0' * 64, payload={}, status='sent'))
        db.commit()

    body = login_as(user.username).get('/api/v1/portal/stats').json()
    assert body['spaces'] == [{'collection_id': collection.id, 'name': collection.name, 'slug': collection.slug, 'total': 4, 'in_chat': 1, 'review': 2, 'failed': 1}]
    assert body['review_waiting'] == 2
    assert body['review_wait_median_hours'] > 20
    assert datetime.fromisoformat(body['review_oldest_since']).replace(tzinfo=timezone.utc) < now - timedelta(hours=49)
    assert len(body['releases_per_week']) == 8
    assert [week['count'] for week in body['releases_per_week']] == [0] * 7 + [1]

    assert login_as(outsider.username).get('/api/v1/portal/stats').json()['spaces'] == []


def test_portal_in_chat_excludes_superseded_and_withdrawn_releases(monkeypatch):
    """A released version replaced by a later released version (also across
    an unreleased one in between) or withdrawn is no longer searched in chat:
    neither the 'in_chat' list nor the per-space stats count it."""
    _configure(monkeypatch)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'portal-inchat-{suffix}', email=f'portal-inchat-{suffix}@example.com')
    collection = _collection(user.id)
    a1, a2 = _job(user.id, collection), _job(user.id, collection)
    b1, b2, b3 = _job(user.id, collection), _job(user.id, collection), _job(user.id, collection)
    withdrawn = _job(user.id, collection)
    with _db() as db:
        # Lineage identity is fixed at insert; chain the fixtures explicitly.
        for job, previous, root, version in ((a2, a1, a1, 2), (b2, b1, b1, 2), (b3, b2, b1, 3)):
            row = db.get(Job, job.id)
            row.previous_job_id, row.lineage_id, row.document_version = previous.id, root.id, version
        for job in (a1, a2, b1, b3, withdrawn):
            db.add(DocumentRelease(job_id=job.id, owner_id=user.id, markdown_snapshot='# x', markdown_sha256='0' * 64, payload={}, status='sent'))
        db.add(KnowledgeWithdrawal(job_id=withdrawn.id, status='sent'))
        db.commit()
    authed = login_as(user.username)

    response = authed.get('/api/v1/portal/documents', params={'review_state': 'in_chat', 'collection_id': collection.id})
    assert response.status_code == 200, response.text
    assert {item['id'] for item in response.json()['items']} == {a2.id, b3.id}
    assert response.json()['total'] == 2
    assert authed.get('/api/v1/portal/stats').json()['spaces'][0]['in_chat'] == 2


def test_auto_release_import_jobs_releases_clean_pages_only(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    user = create_test_user(
        username=f'portal-auto-{uuid.uuid4().hex[:8]}',
        password='Password123!',
        role=UserRole.USER,
        email=f'portal-auto-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(user.id)
    manual_run = _import_run(ImportRunStatus.FINISHED, owner_id=user.id)
    auto_run = _import_run(ImportRunStatus.FINISHED, owner_id=user.id)
    db = _db()
    try:
        db.get(ImportRun, auto_run.id).options = {'auto_release': True}
        db.commit()
    finally:
        db.close()
    manual_job = _job(user.id, collection, import_run_id=manual_run.id)
    clean_job = _job(user.id, collection, import_run_id=auto_run.id)
    grade_c_job = _job(user.id, collection, import_run_id=auto_run.id)
    db = _db()
    try:
        job = db.get(Job, grade_c_job.id)
        job.processing_info = {**job.processing_info, 'execution': {'quality_gate': {'grade': 'C', 'recommendation': 'review'}}}
        db.commit()
    finally:
        db.close()

    db = _db()
    try:
        assert publication_tasks.auto_release_import_jobs(db, manual_run.id) == 0
        assert publication_tasks.auto_release_import_jobs(db, auto_run.id) == 1
        released = set(db.scalars(select(DocumentRelease.job_id)).all())
    finally:
        db.close()
    assert clean_job.id in released
    assert manual_job.id not in released
    assert grade_c_job.id not in released


def test_collection_upload_with_a_profile_starts_the_job_without_the_rate_limited_restart(monkeypatch):
    owner = create_test_user(
        username=f'portal-upload-start-{uuid.uuid4().hex[:8]}',
        email=f'portal-upload-start-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(owner.id)
    process_calls: list[tuple] = []
    monkeypatch.setattr('app.api.routes.process_job.delay', lambda *args: process_calls.append(args))
    authed = login_as(owner.username)
    # The upload must not count against the rate limit that stopped large
    # batches at ~60 files (POST /jobs/{id}/restart).
    monkeypatch.setattr(security.rate_limiter, 'check', lambda client_id: (_ for _ in ()).throw(AssertionError('rate limited')))

    job_ids = []
    for index in range(3):
        response = authed.post(
            f'/api/v1/collections/{collection.id}/upload',
            files={'file': (f'bulk-{index}.pdf', f'%PDF-bulk-{index}'.encode(), 'application/pdf')},
            data={'profile_id': 'ppocrv6_tiny'},
        )
        assert response.status_code == 200, response.text
        job_ids.append(response.json()['job_id'])
    assert [call[0] for call in process_calls] == job_ids
    assert all(call[2] == 'collection' for call in process_calls)
    db = _db()
    try:
        assert db.get(Job, job_ids[0]).processing_info['settings']['profile_id'] == 'ppocrv6_tiny'
    finally:
        db.close()

    unknown = authed.post(
        f'/api/v1/collections/{collection.id}/upload',
        files={'file': ('unknown.pdf', b'%PDF-unknown', 'application/pdf')},
        data={'profile_id': 'no-such-profile'},
    )
    assert unknown.status_code == 422
    # Without a profile the upload only stores the file, as before.
    stored = authed.post(f'/api/v1/collections/{collection.id}/upload', files={'file': ('later.pdf', b'%PDF-later', 'application/pdf')})
    assert stored.status_code == 200
    assert len(process_calls) == 3


def test_collection_upload_reports_a_start_it_could_not_queue(monkeypatch):
    owner = create_test_user(
        username=f'portal-upload-queue-{uuid.uuid4().hex[:8]}',
        email=f'portal-upload-queue-{uuid.uuid4().hex[:8]}@example.com',
    )
    collection = _collection(owner.id)

    def _broker_down(*args):
        raise ConnectionError('broker down')

    monkeypatch.setattr('app.api.routes.process_job.delay', _broker_down)
    response = login_as(owner.username).post(
        f'/api/v1/collections/{collection.id}/upload',
        files={'file': ('queued.pdf', b'%PDF-queued', 'application/pdf')},
        data={'profile_id': 'ppocrv6_tiny'},
    )
    assert response.status_code == 200, response.text
    assert response.json()['start_error']
    assert response.json()['status'] == 'PENDING'


def test_only_the_lineage_head_is_released_and_superseded_releases_are_never_redelivered(monkeypatch):
    """Lineage end to end on the Ingest side: the lineage identity is fixed at
    insert, only the newest version may be released (also across an
    unreleased version in between), and an older release is never delivered
    to Knowledge again once a newer version is released."""
    _configure(monkeypatch)
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'portal-head-{suffix}', email=f'portal-head-{suffix}@example.com')
    collection = _collection(user.id)
    authed = login_as(user.username)

    def release(job):
        sha = authed.get(f'/api/v1/portal/documents/{job.id}').json()['markdown_sha256']
        return authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': sha})

    v1 = _job(user.id, collection)
    first = release(v1)
    assert first.status_code == 202, first.text
    v2 = _job(user.id, collection, previous=v1)
    v3 = _job(user.id, collection, previous=v2)
    assert {v1.lineage_id, v2.lineage_id, v3.lineage_id} == {v1.id}

    assert authed.get(f'/api/v1/portal/documents/{v2.id}').json()['can_release'] is False
    refused = release(v2)
    assert refused.status_code == 409 and 'only the current version' in refused.text
    # Bulk release of v2+v3 (scenario f): only the head goes out.
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda release_id: None)
    bulk = authed.post('/api/v1/portal/documents/bulk', json={'job_ids': [v2.id, v3.id], 'action': 'release'})
    assert bulk.status_code == 200, bulk.text
    assert bulk.json()['done'] == 1
    assert [(item['job_id'], item['reason']) for item in bulk.json()['errors']] == [(v2.id, 'Nicht die aktuelle Version')]
    with _db() as db:
        head_id = db.scalar(select(DocumentRelease.id).where(DocumentRelease.job_id == v3.id))

    with _db() as db:
        db.get(DocumentRelease, first.json()['id']).status = 'failed'
        db.commit()
    assert authed.post(f"/api/v1/portal/releases/{first.json()['id']}/retry").status_code == 409
    assert authed.post(f'/api/v1/portal/documents/{v1.id}/reindex').status_code == 409

    sent = []
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(publication_tasks, 'send_knowledge_event', lambda *args, **kwargs: sent.append(args) or (204, None))
    with _db() as db:
        db.get(DocumentRelease, first.json()['id']).status = 'pending'
        db.commit()
    publication_tasks.deliver_release.run(first.json()['id'])
    publication_tasks.deliver_release.run(head_id)
    assert [payload['job_id'] for _url, payload, *_rest in sent] == [v3.id]
    assert sent[0][1]['lineage_id'] == v1.id and sent[0][1]['document_version'] == 3
    with _db() as db:
        stale = db.get(DocumentRelease, first.json()['id'])
        assert stale.status == 'failed' and 'Superseded' in stale.error_message

    with _db() as db:
        db.add(Job(
            original_filename='fork.pdf', upload_path='/tmp/fork.pdf', status=JobStatus.FINISHED, owner_id=user.id,
            previous_job_id=v1.id, document_version=2,
        ))
        with pytest.raises(IntegrityError):
            db.commit()


def test_retry_of_a_withdrawn_release_is_refused(monkeypatch):
    """A withdrawn document is never delivered to Knowledge again,
    not even through 'Erneut senden'."""
    _configure(monkeypatch)
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    suffix = uuid.uuid4().hex[:8]
    user = create_test_user(username=f'portal-wdr-{suffix}', email=f'portal-wdr-{suffix}@example.com')
    job = _job(user.id, _collection(user.id))
    authed = login_as(user.username)
    sha = authed.get(f'/api/v1/portal/documents/{job.id}').json()['markdown_sha256']
    release_id = authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': sha}).json()['id']
    with _db() as db:
        db.get(DocumentRelease, release_id).status = 'failed'
        db.add(KnowledgeWithdrawal(job_id=job.id, status='sent'))
        db.commit()
    response = authed.post(f'/api/v1/portal/releases/{release_id}/retry')
    assert response.status_code == 409 and 'withdrawn' in response.text
    with _db() as db:
        assert db.get(DocumentRelease, release_id).status == 'failed'


def _knowledge_answers(monkeypatch, *answers):
    sent = []
    pending = list(answers)

    def fetch(_url, *, body, **_kwargs):
        sent.append(json.loads(body))
        status_code, content = pending.pop(0)
        return SimpleNamespace(status_code=status_code, body=json.dumps(content).encode())

    monkeypatch.setattr(webhooks, 'safe_fetch', fetch)
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(publication_tasks.deliver_release, 'delay', lambda release_id: None)
    monkeypatch.setattr(publication_tasks.notify_collection_registry_changed, 'delay', lambda slug: None)
    return sent


def _release_of(job_id: str) -> DocumentRelease:
    with _db() as db:
        return db.scalar(select(DocumentRelease).where(DocumentRelease.job_id == job_id))


def _released_job(authed, job: Job) -> str:
    sha = authed.get(f'/api/v1/portal/documents/{job.id}').json()['markdown_sha256']
    response = authed.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': sha})
    assert response.status_code == 202, response.text
    return response.json()['id']


def _versions(job: Job) -> list[Job]:
    with _db() as db:
        return list(db.scalars(select(Job).where(Job.lineage_id == job.lineage_id).order_by(Job.document_version)))


@pytest.mark.parametrize('action', ['retry', 'reindex', 'collection'])
def test_document_knowledge_has_withdrawn_returns_as_a_new_version(monkeypatch, action):
    _configure(monkeypatch)
    withdrawn = (200, {'status': 'withdrawn'})
    sent = _knowledge_answers(monkeypatch, withdrawn, withdrawn, (202, {'status': 'accepted'}))
    releaser, member = _auto_user('portal-restored'), _auto_user('portal-restored-member')
    collection = _collection(releaser.id)
    with _db() as db:
        db.add(CollectionGrant(collection_id=collection.id, user_id=member.id, role=CollectionRole.OWNER))
        db.commit()
    job = _job(releaser.id, collection)
    release_id = _released_job(login_as(releaser.username), job)
    authed = login_as(member.username)

    def in_chat():
        listing = authed.get('/api/v1/portal/documents', params={'review_state': 'in_chat', 'collection_id': collection.id})
        stats = authed.get('/api/v1/portal/stats').json()['spaces'][0]
        assert stats['in_chat'] == listing.json()['total']
        return [item['id'] for item in listing.json()['items']], stats['failed']

    publication_tasks.deliver_release.run(release_id)
    release = _release_of(job.id)
    assert (release.status, release.error_message, release.next_attempt_at) == ('failed', webhooks.RELEASE_WITHDRAWN, None)
    assert in_chat() == ([], 1)

    with _db() as db:
        requeue_releases_for_index_rebuild(db)
        db.commit()
    publication_tasks.deliver_release.run(release_id)
    assert _release_of(job.id).error_message == webhooks.RELEASE_WITHDRAWN
    assert len(_versions(job)) == 1

    url = {
        'retry': f'/api/v1/portal/releases/{release_id}/retry',
        'reindex': f'/api/v1/portal/documents/{job.id}/reindex',
        'collection': f'/api/v1/portal/collections/{collection.id}/reindex',
    }[action]
    response = authed.post(url)
    assert response.status_code == 200, response.text
    publication_tasks.deliver_release.run(release_id)
    first, second = _versions(job)
    assert (second.previous_job_id, second.document_version) == (first.id, 2)
    assert second.processing_info['execution'] == first.processing_info['execution']
    renewed = _release_of(second.id)
    assert (renewed.status, renewed.owner_id) == ('pending', member.id)
    assert '# Guide' in renewed.markdown_snapshot
    assert (_release_of(first.id).status, _release_of(first.id).error_message) == ('sent', None)
    publication_tasks.deliver_release.run(renewed.id)
    assert [payload['job_id'] for payload in sent] == [job.id, job.id, second.id]
    assert in_chat() == ([second.id], 0)


def test_new_version_of_a_withdrawn_document_needs_an_active_releaser(monkeypatch):
    _configure(monkeypatch)
    _knowledge_answers(monkeypatch, (200, {'status': 'withdrawn'}))
    user = _auto_user('portal-restored-inactive')
    job = _job(user.id, _collection(user.id))
    authed = login_as(user.username)
    release_id = _released_job(authed, job)
    publication_tasks.deliver_release.run(release_id)
    assert authed.post(f'/api/v1/portal/releases/{release_id}/retry').status_code == 200
    with _db() as db:
        db.get(User, user.id).is_active = False
        db.commit()
    publication_tasks.deliver_release.run(release_id)
    assert _release_of(job.id).status == 'failed'
    assert len(_versions(job)) == 1


@pytest.mark.parametrize('answer, status, in_chat', [
    ((409, {'detail': 'document version is superseded'}), 'failed', False),
    ((200, {'status': 'duplicate'}), 'sent', True),
])
def test_previous_version_counts_as_in_chat_only_if_knowledge_still_serves_it(monkeypatch, answer, status, in_chat):
    _configure(monkeypatch)
    accepted = (202, {'status': 'accepted'})
    sent = _knowledge_answers(monkeypatch, accepted, accepted, answer, accepted)
    user = _auto_user('portal-previous')
    collection = _collection(user.id)
    authed = login_as(user.username)
    v1 = _job(user.id, collection)
    v1_release = _released_job(authed, v1)
    publication_tasks.deliver_release.run(v1_release)
    v2 = _job(user.id, collection, previous=v1)
    publication_tasks.deliver_release.run(_released_job(authed, v2))

    def listed():
        listing = authed.get('/api/v1/portal/documents', params={'review_state': 'in_chat', 'collection_id': collection.id})
        return [item['id'] for item in listing.json()['items']]

    assert listed() == [v2.id]
    assert authed.delete(f'/api/v1/jobs/{v2.id}', params={'withdraw': 'true'}).status_code == 200
    assert listed() == []
    publication_tasks.deliver_release.run(v1_release)
    assert [payload['job_id'] for payload in sent] == [v1.id, v2.id, v1.id]
    assert _release_of(v1.id).status == status
    assert listed() == ([v1.id] if in_chat else [])
    if in_chat:
        return
    assert authed.post(f'/api/v1/portal/documents/{v1.id}/reindex').status_code == 200
    publication_tasks.deliver_release.run(v1_release)
    renewed = _versions(v1)[-1]
    publication_tasks.deliver_release.run(_release_of(renewed.id).id)
    assert sent[-1]['job_id'] == renewed.id != v1.id
    assert listed() == [renewed.id]


@pytest.mark.parametrize('answer', [
    (200, {'status': 'withdrawn'}),
    (409, {'detail': 'document version is superseded'}),
    (409, {'detail': 'job already has a different release'}),
])
def test_failed_release_no_longer_counts_as_failed_once_it_is_replaced(monkeypatch, answer):
    _configure(monkeypatch)
    _knowledge_answers(monkeypatch, answer)
    user = _auto_user('portal-replaced')
    collection = _collection(user.id)
    authed = login_as(user.username)
    old = _job(user.id, collection)
    publication_tasks.deliver_release.run(_released_job(authed, old))

    def failed():
        listing = authed.get('/api/v1/portal/documents', params={'review_state': 'failed', 'collection_id': collection.id}).json()
        assert listing['total'] == len(listing['items']) == authed.get('/api/v1/portal/stats').json()['spaces'][0]['failed']
        return [item['id'] for item in listing['items']]

    assert failed() == [old.id]
    new = _job(user.id, collection, previous=old)
    assert failed() == [old.id]
    _released_job(authed, new)
    assert _release_of(old.id).status == 'failed'
    assert failed() == []


def test_new_version_moves_past_the_versions_a_restore_has_lost(monkeypatch):
    _configure(monkeypatch)
    accepted = (202, {'status': 'accepted'})
    taken = (409, {'detail': 'version already held by another job of this lineage'})
    sent = _knowledge_answers(monkeypatch, (409, {'detail': 'document version is superseded'}), taken, taken, accepted)
    user = _auto_user('portal-lost-versions')
    collection = _collection(user.id)
    authed = login_as(user.username)
    job = _job(user.id, collection)
    release_id = _released_job(authed, job)
    publication_tasks.deliver_release.run(release_id)
    for number in (2, 3, 4):
        assert authed.post(f'/api/v1/portal/documents/{_versions(job)[-1].id}/reindex').status_code == 200
        publication_tasks.deliver_release.run(release_id)
        assert [version.document_version for version in _versions(job)] == list(range(1, number + 1))
        release_id = _release_of(_versions(job)[-1].id).id
        publication_tasks.deliver_release.run(release_id)
        newest = _release_of(_versions(job)[-1].id)
        assert (newest.status, newest.error_message) == (
            ('sent', None) if number == 4 else ('failed', webhooks.RELEASE_VERSION_TAKEN)
        )
    assert [payload['document_version'] for payload in sent] == [1, 2, 3, 4]
    listing = authed.get('/api/v1/portal/documents', params={'review_state': 'in_chat', 'collection_id': collection.id}).json()
    assert [item['id'] for item in listing['items']] == [_versions(job)[-1].id]


def test_deleting_an_old_version_leaves_the_current_release_alone(monkeypatch):
    _configure(monkeypatch)
    accepted = (202, {'status': 'accepted'})
    _knowledge_answers(monkeypatch, accepted, accepted)
    user = _auto_user('portal-old-version')
    collection = _collection(user.id)
    authed = login_as(user.username)
    v1 = _job(user.id, collection)
    publication_tasks.deliver_release.run(_released_job(authed, v1))
    v2 = _job(user.id, collection, previous=v1)
    publication_tasks.deliver_release.run(_released_job(authed, v2))
    assert authed.delete(f'/api/v1/jobs/{v1.id}', params={'withdraw': 'true'}).status_code == 200
    assert _release_of(v2.id).status == 'sent'


# --- Auto-release safety net ---------------------------------------------

# The sweep is global over the shared test database. Its clock runs 30 days
# ahead here, so rows other tests left behind are long out of its window;
# the rows below are aged against this clock.
_SWEEP_NOW = datetime.now(timezone.utc) + timedelta(days=30)


def _auto_run(owner_id: str, *, finished_ago: timedelta | None = timedelta(minutes=10), status: ImportRunStatus = ImportRunStatus.FINISHED, auto_release: bool = True) -> ImportRun:
    run = _import_run(status, owner_id=owner_id)
    with _db() as db:
        row = db.get(ImportRun, run.id)
        row.options = {'auto_release': True} if auto_release else {}
        row.finished_at = _SWEEP_NOW - finished_ago if finished_ago is not None else None
        db.commit()
    return run


def _set_info(job: Job, **sections) -> None:
    with _db() as db:
        row = db.get(Job, job.id)
        info = dict(row.processing_info)
        for key, value in sections.items():
            info[key] = {**info.get(key, {}), **value} if isinstance(value, dict) else value
        row.processing_info = info
        db.commit()


def _finished_after_run(job: Job, ago: timedelta) -> None:
    """A document process_job finished after its run (late attachment);
    that write also set updated_at."""
    _set_info(job, execution={'status': 'finished', 'finished_at': (_SWEEP_NOW - ago).isoformat()})
    with _db() as db:
        db.get(Job, job.id).updated_at = _SWEEP_NOW - ago
        db.commit()


def _released_ids() -> set[str]:
    with _db() as db:
        return set(db.scalars(select(DocumentRelease.job_id)).all())


@pytest.fixture
def sweep_redis(monkeypatch):
    from tests.conftest import _FakeRedis

    _configure(monkeypatch)
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda release_id: None)
    monkeypatch.setattr(publication_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(publication_tasks, '_now', lambda: _SWEEP_NOW)

    class _SweepRedis(_FakeRedis):
        def __init__(self) -> None:
            super().__init__()
            self.sets: dict[str, set] = {}
            self.hashes: dict[str, dict] = {}

        def sadd(self, key, *values):
            self.sets.setdefault(key, set()).update(values)
            return len(values)

        def smembers(self, key):
            return set(self.sets.get(key, set()))

        def hincrby(self, key, field, amount=1):
            values = self.hashes.setdefault(key, {})
            values[field] = values.get(field, 0) + amount
            return values[field]

    fake = _SweepRedis()
    monkeypatch.setattr(publication_tasks.Redis, 'from_url', lambda *a, **kw: fake)
    return fake


def _auto_user(prefix: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com')


def test_auto_release_sweep_releases_finished_jobs_missed_by_the_inline_call(sweep_redis):
    user = _auto_user('portal-sweep')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    missed = _job(user.id, collection, import_run_id=run.id)
    # A long run: this page finished hours before the run did; the clock is
    # the run's end, when the inline release should have happened.
    early_page = _job(user.id, collection, import_run_id=run.id)
    with _db() as db:
        db.get(Job, early_page.id).updated_at = _SWEEP_NOW - timedelta(hours=3)
        db.commit()

    assert publication_tasks.sweep_auto_release() == 2
    assert {missed.id, early_page.id} <= _released_ids()

    # Throttled to one sweep per 300 s across replicas: a document missed
    # right after this sweep waits for the next one.
    late_run = _auto_run(user.id)
    late = _job(user.id, collection, import_run_id=late_run.id)
    assert publication_tasks.sweep_auto_release() == 0
    assert late.id not in _released_ids()
    sweep_redis._counts.clear()
    assert publication_tasks.sweep_auto_release() == 1
    assert late.id in _released_ids()


def test_auto_release_stops_with_the_account_of_its_owner(sweep_redis):
    user = _auto_user('auto-deactivated')
    run = _auto_run(user.id, finished_ago=timedelta(hours=2))
    job = _job(user.id, _collection(user.id), import_run_id=run.id)
    with _db() as db:
        db.get(User, user.id).is_active = False
        db.commit()
    with _db() as db:
        assert publication_tasks.auto_release_import_jobs(db, run.id) == 0
    assert job.id not in _released_ids()


def test_auto_release_sweep_catches_up_attachments_finished_after_their_run(sweep_redis):
    user = _auto_user('portal-sweep-late')
    collection = _collection(user.id)
    run = _auto_run(user.id, finished_ago=timedelta(hours=3))
    overdue = _job(user.id, collection, import_run_id=run.id)
    just_finished = _job(user.id, collection, import_run_id=run.id)  # its process_job may still be releasing it
    long_ago = _job(user.id, collection, import_run_id=run.id)
    _finished_after_run(overdue, timedelta(minutes=10))
    _finished_after_run(just_finished, timedelta(minutes=2))
    _finished_after_run(long_ago, timedelta(hours=2))
    page = _job(user.id, collection, import_run_id=run.id)  # finished with the run, 3 h ago

    assert publication_tasks.sweep_auto_release() == 1
    released = _released_ids()
    assert overdue.id in released
    assert not {just_finished.id, long_ago.id, page.id} & released


def test_auto_release_skips_reviewer_skipped_or_parked_documents(sweep_redis):
    user = _auto_user('portal-auto-decided')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    clean = _job(user.id, collection, import_run_id=run.id)
    decided = {}
    for decision in ('skipped', 'parked'):
        job = _job(user.id, collection, import_run_id=run.id)
        # Decided while the run was still going, before the release reached it.
        _set_info(job, portal_review={'decision': decision, 'by': user.id})
        decided[decision] = job

    with _db() as db:
        assert publication_tasks.auto_release_import_jobs(db, run.id) == 1
    released = _released_ids()
    assert clean.id in released
    assert not {job.id for job in decided.values()} & released

    # The sweep never even picks them.
    with _db() as db:
        candidates = {job_id for _, job_id in publication_tasks._auto_release_candidates(db, _SWEEP_NOW)}
    assert not {job.id for job in decided.values()} & candidates
    assert publication_tasks.sweep_auto_release() == 0


def test_auto_release_sweep_ignores_runs_without_auto_release_and_recent_jobs(sweep_redis):
    user = _auto_user('portal-sweep-ignore')
    collection = _collection(user.id)
    manual_run = _auto_run(user.id, auto_release=False)
    running_run = _auto_run(user.id, status=ImportRunStatus.RUNNING)
    too_recent_run = _auto_run(user.id, finished_ago=timedelta(minutes=2))  # its inline call may still run
    too_old_run = _auto_run(user.id, finished_ago=timedelta(hours=2))
    no_end_run = _auto_run(user.id, finished_ago=None)
    auto_run = _auto_run(user.id)
    ignored = [
        _job(user.id, collection, import_run_id=run.id)
        for run in (manual_run, running_run, too_recent_run, too_old_run, no_end_run)
    ]
    unfinished = _job(user.id, collection, import_run_id=auto_run.id)
    with _db() as db:
        db.get(Job, unfinished.id).status = JobStatus.PENDING
        db.commit()

    with _db() as db:
        candidates = {job_id for _, job_id in publication_tasks._auto_release_candidates(db, _SWEEP_NOW)}
    assert not {job.id for job in (*ignored, unfinished)} & candidates
    assert publication_tasks.sweep_auto_release() == 0


def test_auto_release_sweep_never_releases_portal_edit_versions(sweep_redis):
    user = _auto_user('portal-sweep-edit')
    collection = _collection(user.id)
    earlier_run = _auto_run(user.id, finished_ago=timedelta(days=2))
    run = _auto_run(user.id)
    original = _job(user.id, collection, import_run_id=run.id)
    with _db() as db:
        db.add(DocumentRelease(job_id=original.id, owner_id=user.id, markdown_snapshot='# x', markdown_sha256='0' * 64, payload={}, status='sent'))
        db.commit()
    # A portal edit (or admin re-ingest version) stays in its predecessor's run.
    edit = _job(user.id, collection, import_run_id=run.id, previous=original)
    # A changed page of a later run chains onto a job of an earlier run: an
    # ordinary auto-released version.
    old_page = _job(user.id, collection, import_run_id=earlier_run.id)
    changed_page = _job(user.id, collection, import_run_id=run.id, previous=old_page)
    for job, previous, version in ((edit, original, 2), (changed_page, old_page, 2)):
        with _db() as db:
            row = db.get(Job, job.id)
            row.lineage_id, row.document_version = db.get(Job, previous.id).lineage_id, version
            db.commit()

    assert publication_tasks.sweep_auto_release() == 1
    released = _released_ids()
    assert edit.id not in released
    assert changed_page.id in released


def test_auto_release_sweep_skips_held_back_documents_and_caps_each_sweep(sweep_redis, caplog):
    """Documents a release would refuse anyway never take one of the 20
    slots; more than 20 overdue ones are released over several sweeps."""
    user = _auto_user('portal-sweep-cap')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    held_back = [_job(user.id, collection, import_run_id=run.id) for _ in range(6)]
    _set_info(held_back[0], settings={'import': {'forced_reimport': True}})
    _set_info(held_back[1], execution={'quality_gate': {'grade': 'C', 'recommendation': 'review'}})
    _set_info(held_back[2], execution={'quality_gate': {'grade': 'B', 'recommendation': 'block'}})
    _set_info(held_back[3], portal_review={'decision': 'parked'})
    # Withdrawn from Knowledge.
    with _db() as db:
        db.add(KnowledgeWithdrawal(job_id=held_back[4].id, status='sent'))
        db.commit()
    # Superseded: a later version of its lineage exists (in another run,
    # released, so it is no candidate either).
    other_run = _auto_run(user.id)
    newer = _job(user.id, collection, import_run_id=other_run.id, previous=held_back[5])
    with _db() as db:
        db.add(DocumentRelease(job_id=newer.id, owner_id=user.id, markdown_snapshot='# x', markdown_sha256='0' * 64, payload={}, status='sent'))
        db.commit()
    overdue = [_job(user.id, collection, import_run_id=run.id) for _ in range(21)]

    with _db() as db:
        candidates = publication_tasks._auto_release_candidates(db, _SWEEP_NOW)
    assert len(candidates) == 21
    assert not {job.id for job in held_back} & {job_id for _, job_id in candidates}

    with caplog.at_level('WARNING', logger=publication_tasks.logger.name):
        assert publication_tasks.sweep_auto_release() == 20
    assert 'more than 20 documents' in caplog.text
    sweep_redis._counts.clear()
    assert publication_tasks.sweep_auto_release() == 1
    released = _released_ids()
    assert {job.id for job in overdue} <= released
    assert not {job.id for job in held_back} & released


def test_auto_release_sweep_is_not_reopened_by_a_reviewer_touching_an_old_document(sweep_redis):
    """Un-parking, an AI analysis or a tag edit changes updated_at; the
    sweep's clock is the run's end, so an old document stays in review."""
    user = _auto_user('portal-sweep-touch')
    collection = _collection(user.id)
    run = _auto_run(user.id, finished_ago=timedelta(days=3))
    old = _job(user.id, collection, import_run_id=run.id)
    with _db() as db:
        db.get(Job, old.id).updated_at = _SWEEP_NOW - timedelta(minutes=10)
        db.commit()

    assert publication_tasks.sweep_auto_release() == 0
    assert old.id not in _released_ids()


def test_auto_release_sweep_counts_only_documents_it_released(sweep_redis, caplog):
    """A candidate the release still refuses (here: no known collection) is
    neither counted nor logged as a catch-up."""
    user = _auto_user('portal-sweep-refused')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    orphan = _job(user.id, collection, import_run_id=run.id)
    _set_info(orphan, settings={'collection_id': 'no-such-collection'})

    with caplog.at_level('WARNING', logger=publication_tasks.logger.name):
        assert publication_tasks.sweep_auto_release() == 0
    assert orphan.id not in _released_ids()
    assert 'auto-release sweep released' not in caplog.text


def test_auto_release_sweep_tries_a_refused_document_only_once(sweep_redis, monkeypatch):
    user = _auto_user('portal-sweep-once')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    orphan = _job(user.id, collection, import_run_id=run.id)
    _set_info(orphan, settings={'collection_id': 'no-such-collection'})
    tried: list[list[str]] = []
    real = publication_tasks.auto_release_import_jobs

    def spy(db, run_id, job_ids=None, errors=None):
        tried.append(list(job_ids or []))
        return real(db, run_id, job_ids, errors)

    monkeypatch.setattr(publication_tasks, 'auto_release_import_jobs', spy)

    assert publication_tasks.sweep_auto_release() == 0
    sweep_redis._counts.clear()
    assert publication_tasks.sweep_auto_release() == 0
    assert [ids for ids in tried if orphan.id in ids] == [[orphan.id]]


def test_auto_release_sweep_retries_a_document_after_a_transient_error(sweep_redis, monkeypatch):
    """A database blip or an object-store timeout is no refusal: the next
    sweep tries the document again and releases it."""
    import app.api.portal as portal_api

    user = _auto_user('portal-sweep-blip')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    blipped = _job(user.id, collection, import_run_id=run.id)
    real = portal_api.release_portal_document
    calls: list[str] = []

    def flaky(job_id, *args, **kwargs):
        calls.append(job_id)
        if len(calls) == 1:
            raise RuntimeError('could not connect to the object store')
        return real(job_id, *args, **kwargs)

    monkeypatch.setattr(portal_api, 'release_portal_document', flaky)

    assert publication_tasks.sweep_auto_release() == 0
    assert blipped.id not in sweep_redis.smembers(publication_tasks._AUTO_RELEASE_REFUSED_KEY)
    sweep_redis._counts.clear()
    assert publication_tasks.sweep_auto_release() == 1
    assert blipped.id in _released_ids()


def test_auto_release_sweep_gives_up_on_a_document_that_keeps_failing(sweep_redis, monkeypatch):
    """Still bounded: after three failed tries the document is refused like
    any other, so it cannot hold the head of the queue for the whole hour."""
    import app.api.portal as portal_api

    user = _auto_user('portal-sweep-broken')
    collection = _collection(user.id)
    run = _auto_run(user.id)
    broken = _job(user.id, collection, import_run_id=run.id)
    calls: list[str] = []

    def failing(job_id, *args, **kwargs):
        calls.append(job_id)
        raise RuntimeError('still broken')

    monkeypatch.setattr(portal_api, 'release_portal_document', failing)
    for _ in range(5):
        publication_tasks.sweep_auto_release()
        sweep_redis._counts.clear()

    assert calls == [broken.id] * 3
    assert broken.id in sweep_redis.smembers(publication_tasks._AUTO_RELEASE_REFUSED_KEY)
    # The shared test database outlives this test's Redis: take the
    # document out of later sweeps.
    with _db() as db:
        db.get(Job, broken.id).status = JobStatus.FAILED
        db.commit()


def test_auto_release_sweep_ignores_documents_adopted_from_a_profile_comparison(sweep_redis):
    """Adoption copies the variant's fresh finished_at but never had an
    inline release; the document stays in review."""
    user = _auto_user('portal-sweep-adopt')
    collection = _collection(user.id)
    run = _auto_run(user.id, finished_ago=timedelta(days=3))
    adopted = _job(user.id, collection, import_run_id=run.id)
    _set_info(adopted, execution={'finished_at': (_SWEEP_NOW - timedelta(minutes=10)).isoformat(), 'adopted_from_comparison': 'cmp-1'})
    with _db() as db:
        db.get(Job, adopted.id).updated_at = _SWEEP_NOW - timedelta(minutes=8)
        db.commit()

    assert publication_tasks.sweep_auto_release() == 0
    assert adopted.id not in _released_ids()
