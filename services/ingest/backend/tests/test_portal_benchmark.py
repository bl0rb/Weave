"""'Profile vergleichen': POST/GET /api/v1/portal/documents/{id}/benchmark
and POST .../benchmark/adopt (app/api/portal_benchmark.py)."""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.models.models import BenchmarkRun, ChatProviderConfig, Collection, CollectionGrant, CollectionLlmAccess, CollectionRole, ImportRunStatus, Job, JobArtifact, JobStatus, Tag, User, user_teams
from app.services import reingest, transcript_refine
from app.services.collection_access import collection_role
from app.services.security import rate_limiter
from tests.conftest import create_test_user, login_as
from tests.test_portal import _collection, _configure, _db, _import_run, _job, _team
from tests.test_portal_artifacts import _artifact
from tests.test_portal_reprocess import _vl_connection

PROFILES = ['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', 'ppocrv6_small']


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    rate_limiter.reset()
    monkeypatch.setattr('app.api.portal._active_process_job_ids', lambda db: set())
    monkeypatch.setattr('app.api.routes._active_process_job_ids', lambda db: set())
    monkeypatch.setattr('app.api.portal_benchmark._active_process_job_ids', lambda db: set())
    yield


@pytest.fixture
def dispatched(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr('app.api.portal_benchmark.process_job.delay', lambda *args: calls.append(args))
    return calls


def _user(prefix: str, *, team_id: str | None = None):
    suffix = uuid.uuid4().hex[:8]
    return create_test_user(username=f'{prefix}-{suffix}', email=f'{prefix}-{suffix}@example.com', team_id=team_id)


def _set_job(job_id: str, **values) -> None:
    with _db() as db:
        job = db.get(Job, job_id)
        for name, value in values.items():
            setattr(job, name, value)
        db.commit()


def _document(prefix: str):
    user = _user(prefix)
    collection = _collection(user.id)
    job = _job(user.id, collection)
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.upload_object_id = None
        stored.upload_mime_type = 'application/pdf'
        stored.upload_size_bytes = 1234
        stored.processing_info = {
            'settings': {
                'collection_id': collection.id, 'profile_id': 'ppocrv6_tiny_structurev3', 'mode': 'single',
                'email': 'owner@example.com', 'department': 'legal', 'webhook_connection_id': 'hook-1',
            },
            'execution': {'quality_gate': {'grade': 'B', 'recommendation': 'allow'}},
            'editor': {'versions': [{'version': 1, 'path': None}]},
            'portal_review': {'decision': 'parked'},
        }
        tag = db.scalar(select(Tag).where(Tag.name == 'vertrag')) or Tag(name='vertrag')
        stored.tags = [tag]
        db.commit()
    return user, collection, job, login_as(user.username)


def _preview(client, job_id: str) -> dict:
    response = client.get(f'/api/v1/portal/documents/{job_id}')
    assert response.status_code == 200, response.text
    return response.json()


def _start(client, job_id: str, sha: str, profiles=None):
    return client.post(
        f'/api/v1/portal/documents/{job_id}/benchmark',
        json={'profile_ids': profiles or PROFILES, 'markdown_sha256': sha},
    )


def _variants(run_id: str) -> list[Job]:
    with _db() as db:
        jobs = db.scalars(select(Job).where(Job.benchmark_run_id == run_id)).all()
        for job in jobs:
            _ = job.tags, job.result_markdown
            db.expunge(job)
        return sorted(jobs, key=lambda job: job.processing_info['settings']['variant_index'])


def _finish(variant_id: str, body: str, *, grade: str = 'A', used_fallback: bool = False) -> None:
    with _db() as db:
        variant = db.get(Job, variant_id)
        variant.status = JobStatus.FINISHED
        variant.result_markdown = f'---\njob_id: {variant_id}\ndocument_version: 1\nengine: paddleocr\nmode: single\n---\n{body}'
        variant.processing_info = {
            **variant.processing_info,
            'execution': {
                'status': 'finished', 'duration_seconds': 4.5, 'page_count': 2, 'used_fallback': used_fallback,
                'quality_gate': {'grade': grade, 'recommendation': 'allow'},
            },
            'runtime': {'engine': 'paddle'},
        }
        db.commit()


def _fail(variant_id: str) -> None:
    _set_job(variant_id, status=JobStatus.FAILED, error_message='VL connection is no longer available')


def test_start_creates_three_hidden_variants_of_the_same_upload(dispatched, process_job_lanes):
    user, collection, job, client = _document('bench-start')
    preview = _preview(client, job.id)
    assert preview['can_benchmark'] is True and preview['can_reprocess'] is True
    connection = _vl_connection()
    profiles = ['ppocrv6_tiny_structurev3', 'ppocrv6_medium_structurev3', f'vl:{connection.id}']

    response = _start(client, job.id, preview['markdown_sha256'], profiles)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body['document_id'] == job.id and body['status'] == 'pending' and body['stale'] is False
    assert body['sections'] is None
    assert [variant['profile_id'] for variant in body['variants']] == profiles
    assert [variant['kind'] for variant in body['variants']] == ['ocr', 'ocr', 'vl']
    assert body['variants'][2]['label'] == 'VL: Portal reprocess VL'
    variants = _variants(body['id'])
    assert len(variants) == 3
    for variant in variants:
        assert variant.upload_path == job.upload_path and variant.upload_size_bytes == 1234
        assert variant.document_version == 1 and variant.previous_job_id is None
        assert variant.lineage_id == variant.id  # never part of the document's chain
        assert variant.owner_id == user.id and variant.status == JobStatus.PENDING
        assert variant.processing_info['execution'] == {'status': 'queued', 'lane': 'interactive'}
        assert [tag.name for tag in variant.tags] == ['vertrag']
        settings_info = variant.processing_info['settings']
        assert 'collection_id' not in settings_info and 'webhook_connection_id' not in settings_info
        assert settings_info['mode'] == 'single' and settings_info['benchmark_run_id'] == body['id']
    assert variants[2].processing_info['settings']['vl_connection_id'] == connection.id
    assert dispatched == [
        (variants[0].id, 'ppocrv6_tiny_structurev3', 'single', 'owner@example.com', 'legal'),
        (variants[1].id, 'ppocrv6_medium_structurev3', 'single', 'owner@example.com', 'legal'),
        (variants[2].id, 'openai_vision', 'single', 'owner@example.com', 'legal'),
    ]
    with _db() as db:
        run = db.get(BenchmarkRun, body['id'])
        assert run.source_job_id == job.id and run.source_markdown_sha256 == preview['markdown_sha256']
        assert run.owner_id == user.id and run.adopted_at is None
        # The document itself is untouched while the comparison runs.
        assert db.get(Job, job.id).status == JobStatus.FINISHED

    # Variants never surface as documents.
    assert client.get(f'/api/v1/portal/documents/{variants[0].id}').status_code == 404
    listed = client.get('/api/v1/portal/documents', params={'collection_id': collection.id}).json()
    assert [item['id'] for item in listed['items']] == [job.id]
    jobs = client.get('/api/v1/jobs').json()
    assert {item['id'] for item in jobs['items']}.isdisjoint({variant.id for variant in variants})
    stats = client.get('/api/v1/portal/stats')
    assert stats.status_code == 200 and sum(space['total'] for space in stats.json()['spaces']) == 1
    assert client.post(f'/api/v1/jobs/{variants[0].id}/restart').status_code == 409
    assert client.delete(f'/api/v1/jobs/{variants[0].id}').status_code == 409
    # The comparison's variants run on the interactive lane.
    assert sorted(process_job_lanes) == sorted((variant['job_id'], 'weave.ingest.ocr.interactive') for variant in body['variants'])


@pytest.mark.parametrize('profiles', [
    PROFILES[:2],
    [PROFILES[0], PROFILES[0], PROFILES[1]],
    [PROFILES[0], PROFILES[1], 'not-a-profile'],
    [PROFILES[0], PROFILES[1], 'vl:missing'],
])
def test_start_rejects_invalid_profile_selections(dispatched, profiles):
    _user_, _collection_, job, client = _document('bench-profiles')
    preview = _preview(client, job.id)
    response = _start(client, job.id, preview['markdown_sha256'], profiles)
    assert response.status_code == 422, response.text
    assert dispatched == []
    with _db() as db:
        assert db.scalars(select(BenchmarkRun).where(BenchmarkRun.source_job_id == job.id)).all() == []


@pytest.mark.parametrize('case', ['stale_hash', 'released', 'import_page', 'import_running', 'active', 'running_status'])
def test_start_gates_mirror_reprocess(monkeypatch, dispatched, case):
    _configure(monkeypatch)
    user, collection, job, client = _document(f'bench-gate-{case}')
    preview = _preview(client, job.id)
    sha = preview['markdown_sha256']
    if case == 'stale_hash':
        sha = '0' * 64
    elif case == 'released':
        monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda *_: None)
        assert client.post(f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': sha}).status_code == 202
        assert _preview(client, job.id)['can_benchmark'] is False
    elif case == 'import_page':
        _set_job(job.id, processing_info={'settings': {'collection_id': collection.id, 'mode': 'import'}})
        assert _preview(client, job.id)['can_benchmark'] is False
    elif case == 'import_running':
        _set_job(job.id, import_run_id=_import_run(ImportRunStatus.RUNNING).id)
    elif case == 'active':
        monkeypatch.setattr('app.api.portal_benchmark._active_process_job_ids', lambda db: {job.id})
    elif case == 'running_status':
        _set_job(job.id, status=JobStatus.RUNNING)
    assert _start(client, job.id, sha).status_code == 409
    assert dispatched == []


def test_start_permissions(dispatched):
    owner = _user('bench-owner', team_id=_team('bench-owner-team').id)
    # A real collection reader: member of a team the collection is shared
    # with for reading (read_teams), not of the owner's team.
    reader_team = _team('bench-readers')
    reader = _user('bench-reader', team_id=reader_team.id)
    outsider = _user('bench-outsider')
    collection = _collection(owner.id, read_teams=[reader_team.name])
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=reader.id, team_id=reader_team.id, role='reader'))
        db.commit()
        assert collection_role(db, db.get(Collection, collection.id), db.get(User, reader.id)) == CollectionRole.READER
    job = _job(owner.id, collection)
    owner_client = login_as(owner.username)
    sha = _preview(owner_client, job.id)['markdown_sha256']
    run_id = _start(owner_client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# A\n\neins\n')
    dispatched.clear()

    for other in (reader, outsider):
        other_client = login_as(other.username)
        assert _start(other_client, job.id, sha).status_code == 404
        assert other_client.get(f'/api/v1/portal/documents/{job.id}/benchmark').status_code == 404
        assert other_client.post(
            f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
            json={'variant_job_id': variant.id, 'markdown_sha256': sha},
        ).status_code == 404
    with _db() as db:
        assert db.get(BenchmarkRun, run_id).adopted_at is None

    # Password-protected documents need their own unlock first.
    _set_job(job.id, password_hash='opaque-password-hash')
    assert _start(owner_client, job.id, sha).status_code == 403
    assert dispatched == []


def test_get_returns_null_then_progress_then_aligned_sections(dispatched):
    _user_, _collection_, job, client = _document('bench-get')
    url = f'/api/v1/portal/documents/{job.id}/benchmark'
    assert client.get(url).json() is None
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    first, second, third = _variants(run_id)

    pending = client.get(url).json()
    assert pending['sections'] is None  # nothing finished yet

    _finish(first.id, '# Guide\n\nText.\n\n# Anhang\n\nTabelle.\n')
    running = client.get(url).json()
    # Sections from the first finished variant on; the others count
    # as without a result until they finish.
    assert running['status'] == 'running'
    assert running['variants'][0]['quality_grade'] == 'A' and running['variants'][1]['quality_grade'] is None
    early = {tuple(row['heading_path']): row for row in running['sections']}
    assert [cell['present'] for cell in early[('Guide',)]['cells']] == [True, False, False]
    assert early[('Guide',)]['differs'] is False

    _finish(second.id, '# Guide\n\nText!\n', grade='B', used_fallback=True)
    _fail(third.id)
    body = client.get(url).json()
    assert body['status'] == 'completed'
    assert [variant['status'] for variant in body['variants']] == ['FINISHED', 'FINISHED', 'FAILED']
    assert body['variants'][1]['used_fallback'] is True and body['variants'][1]['duration_seconds'] == 4.5
    assert body['variants'][2]['error_message'] == 'VL connection is no longer available'
    rows = {tuple(row['heading_path']): row for row in body['sections']}
    assert rows[('Guide',)]['differs'] is True
    assert [cell['lines'] for cell in rows[('Guide',)]['cells']] == [['Text.'], ['Text!'], []]
    assert [cell['present'] for cell in rows[('Anhang',)]['cells']] == [True, False, False]
    assert rows[('Anhang',)]['differs'] is True


def test_adopt_replaces_the_complete_extraction(dispatched):
    user, collection, job, client = _document('bench-adopt')
    preview = _preview(client, job.id)
    run_id = _start(client, job.id, preview['markdown_sha256']).json()['id']
    first, second, third = _variants(run_id)
    _finish(first.id, '# Guide\n\nAlt.\n')
    _finish(second.id, '# Neu\n\nVollständig ersetzt.\n', grade='B')
    _fail(third.id)

    response = client.post(
        f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
        json={'variant_job_id': second.id, 'markdown_sha256': preview['markdown_sha256']},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body['adopted_job_id'] == second.id and body['adopted_by'] == user.username and body['sections'] is None
    updated = _preview(client, job.id)
    assert '# Neu\n\nVollständig ersetzt.' in updated['markdown'] and '# Guide' not in updated['markdown']
    # Identity stays the document's, not the variant's.
    assert f'job_id: {job.id}' in updated['markdown'] and second.id not in updated['markdown']
    assert f'collection: {collection.slug}' in updated['markdown']
    assert updated['quality_grade'] == 'B' and updated['profile_id'] == 'ppocrv6_medium_structurev3'
    with _db() as db:
        document = db.get(Job, job.id)
        assert document.status == JobStatus.FINISHED and document.document_version == 1
        info = document.processing_info
        assert 'editor' not in info and 'portal_review' not in info
        assert info['settings']['previous_profile_id'] == 'ppocrv6_tiny_structurev3'
        assert info['settings']['collection_id'] == collection.id
        assert info['execution']['quality_gate']['grade'] == 'B' and info['execution']['page_count'] == 2
        # Marks the adoption for the auto-release sweep: no inline
        # release ever ran for it.
        assert info['execution']['adopted_from_comparison'] == run_id
        assert info['runtime'] == {'engine': 'paddle'}
        run = db.get(BenchmarkRun, run_id)
        assert run.adopted_job_id == second.id and run.adopted_by_id == user.id and run.adopted_at is not None
        # The other two variants are gone; the adopted one is kept.
        assert [variant.id for variant in db.scalars(select(Job).where(Job.benchmark_run_id == run_id))] == [second.id]

    again = client.post(
        f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
        json={'variant_job_id': second.id, 'markdown_sha256': updated['markdown_sha256']},
    )
    assert again.status_code == 409


def test_adopt_writes_the_document_identity_and_notifies(monkeypatch, dispatched):
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        'app.api.portal_benchmark.webhook_tasks.stage_job_event',
        lambda db, job, event: events.append((job.id, event)) or [],
    )
    user = _user('bench-identity')
    collection = _collection(user.id)
    first = _job(user.id, collection)
    job = _job(user.id, collection, previous=first)
    with _db() as db:
        stored = db.get(Job, job.id)
        stored.processing_info = {
            'settings': {
                'collection_id': collection.id, 'collection_slug': collection.slug, 'collection_name': collection.name,
                'profile_id': 'ppocrv6_tiny_structurev3', 'mode': 'single', 'webhook_connection_id': 'hook-1',
            },
            'execution': {'quality_gate': {'grade': 'A', 'recommendation': 'allow'}},
        }
        db.commit()
    client = login_as(user.username)
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# Neu\n\nText.\n')

    response = client.post(
        f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
        json={'variant_job_id': variant.id, 'markdown_sha256': sha},
    )

    assert response.status_code == 200, response.text
    # The stored result (served raw by /download, /preview, the exports)
    # carries the document's identity, not the hidden variant's.
    download = client.get(f'/api/v1/jobs/{job.id}/download')
    assert download.status_code == 200, download.text
    for markdown in (download.text, _stored_markdown(job.id)):
        assert variant.id not in markdown
        assert f'job_id: {job.id}' in markdown and 'document_version: 2' in markdown
        assert f'previous_job_id: {first.id}' in markdown
        assert f'collection: {collection.slug}' in markdown and f'collection_name: {collection.name}' in markdown
        assert f'content_sha256: {job.content_sha256}' in markdown
        assert 'engine: paddleocr' in markdown and markdown.endswith('---\n# Neu\n\nText.\n')
    # Like the end of a reprocess: the document's webhook subscription hears of it.
    assert events == [(job.id, 'job.finished'), (job.id, 'document.processed')]


def test_adopt_commits_its_deliveries_with_the_adoption_and_enqueues_after(monkeypatch, dispatched):
    from app.models.models import WebhookConnection, WebhookDelivery

    user = _user('bench-outbox')
    collection = _collection(user.id)
    job = _job(user.id, collection)
    with _db() as db:
        connection = WebhookConnection(
            owner_id=user.id, name='n8n', url='https://n8n.example.com/webhook/adopt',
            events=['job.finished', 'document.processed'], enabled=True,
        )
        db.add(connection)
        db.flush()
        stored = db.get(Job, job.id)
        stored.processing_info = {
            'settings': {
                'collection_id': collection.id, 'collection_slug': collection.slug, 'collection_name': collection.name,
                'profile_id': 'ppocrv6_tiny_structurev3', 'mode': 'single', 'webhook_connection_id': connection.id,
            },
            'execution': {'quality_gate': {'grade': 'A', 'recommendation': 'allow'}},
        }
        db.commit()
    client = login_as(user.username)
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# Neu\n\nText.\n')
    seen: list[tuple] = []

    def _send_task(name, args=None, **kwargs):
        # What a worker picking the message up right away would read.
        with _db() as probe:
            delivery = probe.get(WebhookDelivery, args[0])
            seen.append((delivery.event, delivery.status, probe.get(BenchmarkRun, run_id).adopted_at is not None))
        raise ConnectionError('broker unreachable')  # the adoption must stand anyway

    monkeypatch.setattr('app.api.portal_benchmark.webhook_tasks.celery_app.send_task', _send_task)
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import Session

    snapshots: list[tuple] = []

    def _after_commit(_session) -> None:
        with _db() as probe:
            adopted = probe.get(BenchmarkRun, run_id).adopted_at is not None
            events = sorted(probe.scalars(select(WebhookDelivery.event).where(WebhookDelivery.job_id == job.id)))
        snapshots.append((adopted, events))

    # On the Session class, not on a sessionmaker: the suite has two copies of
    # conftest (`conftest` and `tests.conftest`, each with its own
    # TestingSessionLocal), and test_api.py swaps get_db to the other one.
    sa_event.listen(Session, 'after_commit', _after_commit)
    try:
        response = client.post(
            f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
            json={'variant_job_id': variant.id, 'markdown_sha256': sha},
        )
    finally:
        sa_event.remove(Session, 'after_commit', _after_commit)

    assert response.status_code == 200, response.text
    assert snapshots, 'the adoption never committed through a Session'
    # The deliveries are part of the adoption's own commit.
    assert next(events for adopted, events in snapshots if adopted) == ['document.processed', 'job.finished']
    assert sorted(seen) == [('document.processed', 'pending', True), ('job.finished', 'pending', True)]
    with _db() as db:
        rows = db.query(WebhookDelivery).filter(WebhookDelivery.job_id == job.id).all()
        assert sorted((d.event, d.status) for d in rows) == [('document.processed', 'pending'), ('job.finished', 'pending')]


def _stored_markdown(job_id: str) -> str:
    with _db() as db:
        return db.get(Job, job_id).result_markdown


def test_adopt_copies_variant_artifacts(dispatched):
    _user_, _collection_, job, client = _document('bench-artifacts')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# Bild\n\n![x](artifacts/x.png)\n')
    _artifact(job.id, filename='old.png')
    _artifact(variant.id, filename='x.png')
    response = client.post(
        f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
        json={'variant_job_id': variant.id, 'markdown_sha256': sha},
    )
    assert response.status_code == 200, response.text
    with _db() as db:
        assert [artifact.filename for artifact in db.scalars(select(JobArtifact).where(JobArtifact.job_id == job.id))] == ['x.png']


def test_adopt_guards(monkeypatch, dispatched):
    _configure(monkeypatch)
    _user_, collection, job, client = _document('bench-adopt-guards')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    first, second, _third = _variants(run_id)
    _finish(first.id, '# A\n\neins\n')
    url = f'/api/v1/portal/documents/{job.id}/benchmark/adopt'

    # Not finished yet.
    assert client.post(url, json={'variant_job_id': second.id, 'markdown_sha256': sha}).status_code == 409
    # A job that is not a variant of this document's comparison.
    other = _job(_user_.id, collection)
    assert client.post(url, json={'variant_job_id': other.id, 'markdown_sha256': sha}).status_code == 404
    assert client.post(url, json={'variant_job_id': job.id, 'markdown_sha256': sha}).status_code == 404
    # Stale preview hash.
    assert client.post(url, json={'variant_job_id': first.id, 'markdown_sha256': '0' * 64}).status_code == 409

    # The document changed after the comparison started.
    _set_job(job.id, result_markdown='---\nengine: paddleocr\n---\n\n# Edited meanwhile\n')
    fresh = _preview(client, job.id)
    assert client.get(f'/api/v1/portal/documents/{job.id}/benchmark').json()['stale'] is True
    response = client.post(url, json={'variant_job_id': first.id, 'markdown_sha256': fresh['markdown_sha256']})
    assert response.status_code == 409 and 'changed after the comparison' in response.json()['detail']

    # Released meanwhile.
    monkeypatch.setattr('app.api.portal.publication_tasks.deliver_release.delay', lambda *_: None)
    assert client.post(
        f'/api/v1/portal/documents/{job.id}/release', json={'markdown_sha256': fresh['markdown_sha256']}
    ).status_code == 202
    assert client.post(url, json={'variant_job_id': first.id, 'markdown_sha256': fresh['markdown_sha256']}).status_code == 409
    with _db() as db:
        assert db.get(BenchmarkRun, run_id).adopted_at is None
        assert '# Edited meanwhile' in db.get(Job, job.id).result_markdown


def test_adopt_by_protected_or_hidden_user_is_refused(dispatched):
    _owner, _collection_, job, client = _document('bench-adopt-authz')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# A\n\neins\n')
    outsider = login_as(_user('bench-adopt-outsider').username)
    url = f'/api/v1/portal/documents/{job.id}/benchmark/adopt'
    assert outsider.post(url, json={'variant_job_id': variant.id, 'markdown_sha256': sha}).status_code == 404
    _set_job(job.id, password_hash='opaque-password-hash')
    assert client.post(url, json={'variant_job_id': variant.id, 'markdown_sha256': sha}).status_code == 403


def test_new_run_replaces_an_unadopted_one(dispatched):
    _user_, _collection_, job, client = _document('bench-replace')
    sha = _preview(client, job.id)['markdown_sha256']
    first_run = _start(client, job.id, sha).json()['id']
    old_variants = [variant.id for variant in _variants(first_run)]
    second_run = _start(client, job.id, sha, [PROFILES[2], PROFILES[1], PROFILES[0]]).json()['id']
    with _db() as db:
        assert db.get(BenchmarkRun, first_run) is None
        assert all(db.get(Job, variant_id) is None for variant_id in old_variants)
        assert len(db.scalars(select(Job).where(Job.benchmark_run_id == second_run)).all()) == 3
    body = client.get(f'/api/v1/portal/documents/{job.id}/benchmark').json()
    assert body['id'] == second_run and [variant['profile_id'] for variant in body['variants']] == [PROFILES[2], PROFILES[1], PROFILES[0]]


@pytest.mark.parametrize('how', ['single', 'bulk', 'collection'])
def test_deleting_the_document_deletes_its_comparisons(dispatched, how):
    user, collection, job, client = _document(f'bench-delete-{how}')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant_ids = [variant.id for variant in _variants(run_id)]
    if how == 'single':
        assert client.delete(f'/api/v1/jobs/{job.id}').status_code == 200
    elif how == 'bulk':
        response = client.post('/api/v1/portal/documents/bulk', json={'job_ids': [job.id], 'action': 'delete'})
        assert response.status_code == 200 and response.json()['done'] == 1, response.text
    else:
        response = client.delete(
            f'/api/v1/collections/{collection.id}', params={'with_content': 'true', 'confirm_name': collection.name}
        )
        assert response.status_code == 200, response.text
    with _db() as db:
        assert db.get(Job, job.id) is None
        assert db.get(BenchmarkRun, run_id) is None
        assert all(db.get(Job, variant_id) is None for variant_id in variant_ids)


def test_discarding_a_reingest_version_deletes_its_comparisons(dispatched):
    user = _user('bench-discard')
    job = _job(user.id, _collection(user.id))
    client = login_as(user.username)
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variant_ids = [variant.id for variant in _variants(run_id)]
    with _db() as db:
        assert reingest._discard_version(db, db.get(Job, job.id)) is True
        db.commit()
    with _db() as db:
        assert db.get(Job, job.id) is None
        assert db.get(BenchmarkRun, run_id) is None
        assert all(db.get(Job, variant_id) is None for variant_id in variant_ids)


def test_variant_jobs_are_only_as_visible_as_their_source_document(dispatched):
    # Variants carry no collection of their own; the generic job routes must
    # not fall back to the owner/team rule and bypass the space's roles.
    team = _team('bench-variant-team')
    owner = _user('bench-variant-owner', team_id=team.id)
    teammate = _user('bench-variant-mate', team_id=team.id)
    collection = _collection(owner.id)
    with _db() as db:
        # The legacy space is shared with the owner's team; take that away so
        # only the owner/team rule could still reach the variants.
        db.execute(delete(CollectionGrant).where(CollectionGrant.collection_id == collection.id, CollectionGrant.team_id == team.id))
        db.commit()
        assert collection_role(db, db.get(Collection, collection.id), db.get(User, teammate.id)) is None
    job = _job(owner.id, collection)
    owner_client = login_as(owner.username)
    sha = _preview(owner_client, job.id)['markdown_sha256']
    run_id = _start(owner_client, job.id, sha).json()['id']
    variant = _variants(run_id)[0]
    _finish(variant.id, '# A\n\neins\n')

    assert owner_client.get(f'/api/v1/jobs/{variant.id}').status_code == 200
    mate_client = login_as(teammate.username)
    for path in (f'/api/v1/jobs/{variant.id}', f'/api/v1/jobs/{variant.id}/preview', f'/api/v1/jobs/{variant.id}/download'):
        assert mate_client.get(path).status_code == 404, path


# --- Cancel one variant ------------------------------------------------


def _cancel_url(job_id: str, variant_id: str) -> str:
    return f'/api/v1/portal/documents/{job_id}/benchmark/variants/{variant_id}/cancel'


def test_cancel_variant_fences_the_worker_and_marks_it_failed(dispatched):
    from app.services import job_attempts

    user, collection, job, client = _document('bench-cancel')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    first, second, third = _variants(run_id)
    # The first one runs on a worker, the second still waits in the queue.
    with _db() as db:
        running = db.get(Job, first.id)
        running.status = JobStatus.RUNNING
        running.claim_token = 'worker-token'
        running.processing_info = job_attempts.open_attempt(
            {**running.processing_info, 'execution': {'status': 'running'}},
            token='worker-token', host='worker-1', task_id='t1', queue='weave.ingest.ocr',
            queued_at=None, started_at=datetime.now(timezone.utc),
        )
        db.commit()

    response = client.post(_cancel_url(job.id, first.id))
    assert response.status_code == 200, response.text
    body = response.json()
    cancelled = next(v for v in body['variants'] if v['job_id'] == first.id)
    assert cancelled['status'] == 'FAILED' and cancelled['cancelled'] is True
    assert client.post(_cancel_url(job.id, second.id)).status_code == 200
    with _db() as db:
        stored = db.get(Job, first.id)
        # The worker's heartbeat and result write find the claim gone.
        assert stored.status == JobStatus.FAILED and stored.claim_token is None
        assert stored.processing_info['execution']['status'] == 'cancelled'
        last = stored.processing_info['attempts'][-1]
        assert (last['outcome'], last['cause']) == ('lost', 'cancelled')
        assert db.get(Job, second.id).status == JobStatus.FAILED
    _finish(third.id, '# Fertig\n\nText.\n')
    # All three terminal now: the run ends and polling stops.
    assert client.get(f'/api/v1/portal/documents/{job.id}/benchmark').json()['status'] == 'completed'


def test_cancel_variant_guards(dispatched):
    user, collection, job, client = _document('bench-cancel-guard')
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    first, second, third = _variants(run_id)

    outsider = login_as(_user('bench-cancel-out').username)
    assert outsider.post(_cancel_url(job.id, first.id)).status_code == 404
    # A variant of another document is not found here.
    _, _, other_job, other_client = _document('bench-cancel-other')
    other_sha = _preview(other_client, other_job.id)['markdown_sha256']
    other_variant = _variants(_start(other_client, other_job.id, other_sha).json()['id'])[0]
    assert client.post(_cancel_url(job.id, other_variant.id)).status_code == 404
    # Finished: nothing left to cancel.
    _finish(first.id, '# A\n\nText.\n')
    assert client.post(_cancel_url(job.id, first.id)).status_code == 409
    # Adopted: the comparison is over (the adopted variant stays, the
    # others are deleted).
    assert client.post(f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
                       json={'variant_job_id': first.id, 'markdown_sha256': sha}).status_code == 200
    _set_job(first.id, status=JobStatus.RUNNING)
    assert client.post(_cancel_url(job.id, first.id)).status_code == 409
    assert client.post(_cancel_url(job.id, second.id)).status_code == 404
    # Protected document: refused like every other change.
    _set_job(job.id, password_hash='opaque-password-hash')
    assert client.post(_cancel_url(job.id, third.id)).status_code == 403


def test_adopt_finished_variant_while_others_still_run(dispatched):
    """The first finished result can be adopted at once; the
    variants still processing are deleted with it and their workers stop
    (the claim is gone)."""
    user, collection, job, client = _document('bench-early')
    preview = _preview(client, job.id)
    run_id = _start(client, job.id, preview['markdown_sha256']).json()['id']
    first, second, third = _variants(run_id)
    _finish(first.id, '# Guide\n\nFrüh fertig.\n')
    _set_job(second.id, status=JobStatus.RUNNING, claim_token='worker-token')

    response = client.post(
        f'/api/v1/portal/documents/{job.id}/benchmark/adopt',
        json={'variant_job_id': first.id, 'markdown_sha256': preview['markdown_sha256']},
    )
    assert response.status_code == 200, response.text
    with _db() as db:
        assert db.get(Job, second.id) is None and db.get(Job, third.id) is None
        assert 'Früh fertig.' in db.get(Job, job.id).result_markdown



def test_cancel_variant_needs_control_and_an_all_cancelled_run_ends(dispatched):
    owner = _user('bench-cancel-owner', team_id=_team('bench-cancel-owner-team').id)
    reader_team = _team('bench-cancel-readers')
    reader = _user('bench-cancel-reader', team_id=reader_team.id)
    collection = _collection(owner.id, read_teams=[reader_team.name])
    with _db() as db:
        db.execute(user_teams.insert().values(user_id=reader.id, team_id=reader_team.id, role='reader'))
        db.commit()
    job = _job(owner.id, collection)
    client = login_as(owner.username)
    sha = _preview(client, job.id)['markdown_sha256']
    run_id = _start(client, job.id, sha).json()['id']
    variants = _variants(run_id)
    # A reader of the space may not cancel -- 404, exactly like start and adopt.
    assert login_as(reader.username).post(_cancel_url(job.id, variants[0].id)).status_code == 404

    for variant in variants:
        assert client.post(_cancel_url(job.id, variant.id)).status_code == 200
    body = client.get(f'/api/v1/portal/documents/{job.id}/benchmark').json()
    assert body['status'] == 'failed'
    assert all(variant['cancelled'] for variant in body['variants'])
    assert body['sections'] == []  # terminal: no "still processing"


def test_a_variant_uses_the_llm_access_of_the_documents_space(dispatched):
    user, collection, job, client = _document('bench-llm')
    _set_job(job.id, processing_info={
        **job.processing_info,
        'settings': {'collection_id': collection.id, 'mode': 'single', 'transcript_instructions': 'Kürze Namen.'},
    })
    run = _start(client, job.id, _preview(client, job.id)['markdown_sha256']).json()
    variant_id = _variants(run['id'])[0].id

    def refinement(db):
        variant = db.get(Job, variant_id)
        return transcript_refine.load_refinement(
            db, variant.processing_info['settings']['transcript_instructions'], variant,
        )

    with _db() as db:
        db.merge(ChatProviderConfig(id='default', name='Zentral', enabled=True, base_url='https://global.example', model='g'))
        db.commit()
        try:
            with pytest.raises(RuntimeError, match='LLM-Zugang'):  # the space has no access
                refinement(db)
            access = CollectionLlmAccess(
                collection_id=collection.id, enabled=True, base_url='https://own.example', model='o',
            )
            db.add(access)
            db.commit()
            assert refinement(db).base_url == 'https://own.example'
            access.enabled, access.global_status = False, 'approved'
            db.commit()
            assert refinement(db).base_url == 'https://global.example'

            db.get(BenchmarkRun, run['id']).source_job_id = None  # the space cannot be told any more
            db.commit()
            with pytest.raises(RuntimeError, match='LLM-Zugang'):
                refinement(db)
        finally:
            db.execute(delete(CollectionLlmAccess))
            db.delete(db.get(ChatProviderConfig, 'default'))
            db.commit()
