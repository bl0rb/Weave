"""An API-source import through the unchanged chunked crawl task, against
an in-memory REST API behind a fake safe_fetch: enumeration into the
frontier (resumable across chunks and time limits), records converted with
API frontmatter, tags and stored attachments whose inline references point
at the stored files, release-time provenance (source_kind 'api'), refresh
fast-skip / force_reimport / skip statuses / missing records, attachment
child provenance and the API refresh floor."""

import copy
import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import yaml
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select

from app.core.config import settings
from app.models.models import (
    Collection, ImportAuthType, ImportPageState, ImportRun, ImportRunStatus, ImportSource, ImportSync, Job, JobArtifact, JobStatus,
)
from app.services import api_source, security
from app.services.publications import canonical_snapshot
from app.services.safe_fetch import SafeFetchError, SafeFetchResponse
from app.workers import import_tasks, refresh_tasks
from app.workers import tasks as worker_tasks
from app.workers.celery_app import celery_app
from app.workers.import_tasks import import_confluence
from tests.conftest import TestingSessionLocal, add_legacy_collection, create_test_user

BASE = 'https://api.example.com/v1'
PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 32
PDF = b'%PDF-1.4 handbook'

ENDPOINT = {
    'list': {
        'request': {'method': 'GET', 'path': '/items'},
        'pagination': {'type': 'offset', 'page_size': 2, 'total_path': 'total'},
        'items_path': 'items', 'id_path': 'id', 'title_path': 'title', 'version_path': None,
    },
    'detail': {'request': {'method': 'GET', 'path': '/items/{id}'}, 'skip_statuses': [403, 404, 410]},
    'record_path': '$',
    'title_path': 'title',
    'content_paths': ['body'],
    'content_format': 'html',
    'tags_path': 'tags[*]',
    'metadata': [{'key': 'language', 'path': 'lang'}],
    'link_template': 'https://ui.example.com/items/{id}',
    'attachments': {
        'enabled': True, 'items_path': 'files[*]', 'id_path': 'id', 'filename_path': 'name', 'media_type_path': 'mime',
        'html_attribute': 'data-file-id', 'download': {'method': 'GET', 'path': '/files/{id}'},
    },
}


def _records() -> dict:
    records = {
        'r1': {
            'title': 'Erster Artikel', 'v': 'v1', 'lang': 'de', 'tags': ['Konto', 'run-tag'],
            'body': '<p>Eins <img data-file-id="img1" src="x" alt="Bild"> und <a data-file-id="doc1" href="#">Handbuch</a></p>',
            'files': [{'id': 'img1', 'name': 'bild', 'mime': 'image/png'}, {'id': 'doc1', 'name': 'handbuch.pdf'}],
        },
    }
    for index in range(2, 6):
        records[f'r{index}'] = {'title': f'Artikel {index}', 'v': 'v1', 'lang': 'en', 'tags': [], 'body': f'<p>Text {index}</p>', 'files': []}
    return records


class ApiServer:
    """The fake REST API behind safe_fetch."""

    def __init__(self):
        self.records = _records()
        self.status: dict[str, int] = {}
        self.failures: dict[str, list[BaseException]] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, url, *, method='GET', headers=None, body=None, **kwargs):
        self.calls.append((method, url, dict(headers or {})))
        parts = urlsplit(url)
        path = parts.path[len('/v1'):]
        query = parse_qs(parts.query)
        pending = self.failures.get(path)
        if pending:
            raise pending.pop(0)
        if path == '/items':
            offset, limit = int(query.get('offset', ['0'])[0]), int(query.get('limit', ['2'])[0])
            ids = list(self.records)[offset:offset + limit]
            payload = {'total': len(self.records), 'items': [{'id': rid, 'title': self.records[rid]['title'], 'v': self.records[rid]['v']} for rid in ids]}
            return self._json(payload, url)
        if path.startswith('/items/'):
            rid = unquote(path[len('/items/'):])
            if rid in self.status:
                return self._json({}, url, status=self.status[rid])
            if rid not in self.records:
                return self._json({}, url, status=404)
            return self._json({'id': rid, **self.records[rid]}, url)
        if path == '/files/img1':
            return SafeFetchResponse(status_code=200, headers={'Content-Type': 'image/png'}, body=PNG, final_url=url)
        if path == '/files/doc1':
            return SafeFetchResponse(status_code=200, headers={'Content-Type': 'application/pdf'}, body=PDF, final_url=url)
        return self._json({}, url, status=404)

    @staticmethod
    def _json(payload, url, status=200):
        return SafeFetchResponse(status_code=status, headers={'Content-Type': 'application/json'}, body=json.dumps(payload).encode(), final_url=url)

    def count(self, path_prefix: str) -> int:
        return sum(1 for _method, url, _headers in self.calls if urlsplit(url).path[len('/v1'):].startswith(path_prefix))


@pytest.fixture()
def sent(monkeypatch):
    monkeypatch.setattr(import_tasks, 'SessionLocal', TestingSessionLocal)
    monkeypatch.setattr(worker_tasks, 'SessionLocal', TestingSessionLocal)
    captured: list[tuple[str, list, dict]] = []
    monkeypatch.setattr(celery_app, 'send_task', lambda name, args=None, **kw: captured.append((name, list(args or []), kw)))
    return captured


@pytest.fixture()
def server(monkeypatch):
    fake = ApiServer()
    monkeypatch.setattr(api_source, 'safe_fetch', fake)
    return fake


def _db():
    return TestingSessionLocal()


def _drain(sent, max_rounds=40):
    others = []
    rounds = 0
    while sent:
        name, args, _kw = sent.pop(0)
        if name == 'import_confluence':
            rounds += 1
            assert rounds <= max_rounds
            import_confluence(*args)
        else:
            others.append((name, args))
    return others


def _setup(*, endpoint=None, ocr_attachments=False, include_attachments=True):
    suffix = uuid.uuid4().hex[:8]
    owner = create_test_user(username=f'api-{suffix}', email=f'api-{suffix}@example.com')
    endpoint = copy.deepcopy(endpoint or ENDPOINT)
    with _db() as db:
        collection = add_legacy_collection(db, owner_id=owner.id, slug=f'api-{suffix}', name='API space')
        source = ImportSource(
            owner_id=owner.id, name='Wissensdatenbank', kind='api', base_url=BASE, server_kind='api',
            auth_type=ImportAuthType.API_KEY, credential_encrypted=security.encrypt_import_credential('KEY-1'),
            api_config={'api_key': {'location': 'header', 'name': 'X-API-Key', 'prefix': ''}},
        )
        db.add(source)
        db.flush()
        options = {
            'max_pages': 200, 'max_depth': 10, 'include_attachments': include_attachments, 'ocr_attachments': ocr_attachments,
            'ocr_profile_id': None, 'folder': '', 'subfolder': '', 'tags': ['run-tag'], 'email': '', 'api': endpoint,
        }
        sync = ImportSync(source_id=source.id, owner_id=owner.id, scope_type='api', scope_value='GET /items #000000000000', collection_id=collection.id, options=options)
        db.add(sync)
        db.flush()
        run_options = {**options, 'collection_id': collection.id, 'collection_slug': collection.slug, 'collection_name': collection.name}
        db.commit()
        env = {'owner': owner, 'source_id': source.id, 'sync_id': sync.id, 'collection_id': collection.id, 'options': run_options}
    env['run_id'] = _new_run(env)
    return env


def _new_run(env, **extra_options) -> str:
    with _db() as db:
        run = ImportRun(
            source_id=env['source_id'], sync_id=env['sync_id'], owner_id=env['owner'].id, kind='api', scope_type='api',
            scope_value='GET /items #000000000000', options={**copy.deepcopy(env['options']), **extra_options},
            state={'frontier': [], 'visited': {}, 'errors': []},
        )
        db.add(run)
        db.commit()
        return run.id


def _run(run_id) -> ImportRun:
    with _db() as db:
        run = db.get(ImportRun, run_id)
        db.expunge(run)
        return run


def _frontmatter(markdown: str) -> dict:
    end = markdown.find('\n---\n', 4)
    return yaml.safe_load(markdown[4:end + 1])


def _jobs(run_id):
    with _db() as db:
        jobs = db.scalars(select(Job).where(Job.import_run_id == run_id).order_by(Job.created_at)).all()
        for job in jobs:
            db.refresh(job)
            _ = [tag.name for tag in job.tags]
            db.expunge(job)
        return jobs


def _page_jobs(run_id):
    return {job.processing_info['settings']['import']['source_page_id']: job for job in _jobs(run_id) if job.processing_info['settings']['mode'] == 'import'}


def test_api_run_imports_records_attachments_and_provenance(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    assert _drain(sent) == []

    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED, run.error_message
    assert run.pages_imported == 5 and run.pages_failed == 0 and run.pages_discovered == 5
    assert run.attachments_saved == 2
    assert run.root_page_title == 'Wissensdatenbank'
    assert server.count('/items/') == 5 and server.count('/items') == 8  # 3 list pages + 5 details
    assert run.state['api_items'] == {} and 'cursor' not in run.state['api_enum']
    assert run.state['api_enum']['done'] is True and run.state['discovery_complete'] is True
    # the api key went to the API only, never into the run
    assert all(headers.get('X-API-Key') == 'KEY-1' for _m, _u, headers in server.calls)
    assert 'KEY-1' not in json.dumps(run.state) and 'KEY-1' not in json.dumps(run.options)

    jobs = _page_jobs(env['run_id'])
    assert sorted(jobs) == ['r1', 'r2', 'r3', 'r4', 'r5']
    first = jobs['r1']
    assert first.status == JobStatus.FINISHED and first.original_filename == 'erster-artikel.md'
    assert first.processing_info['execution'] == {'status': 'finished', 'engine': 'api-import'}
    assert first.upload_mime_type == 'text/html' and first.upload_path.endswith('.html')
    provenance = first.processing_info['settings']['import']
    assert provenance['source_kind'] == 'api' and provenance['source_url'] == 'https://ui.example.com/items/r1'
    assert provenance['external_id'] == 'r1' and provenance['fetched_at'].endswith('Z')
    assert provenance['attachments_signature']
    assert first.processing_info['settings']['folder'] == 'imports/wissensdatenbank'
    meta = _frontmatter(first.result_markdown)
    assert meta['title'] == 'Erster Artikel' and meta['api_source'] == 'Wissensdatenbank' and meta['external_id'] == 'r1'
    assert meta['source'] == 'https://ui.example.com/items/r1' and meta['language'] == 'de'
    assert meta['collection_name'] == 'API space'
    # Inline references point at the stored artifacts (extension appended).
    assert '![Bild](artifacts/bild.png)' in first.result_markdown
    assert '[Handbuch](artifacts/handbuch.pdf)' in first.result_markdown
    assert 'weave-artifact' not in first.result_markdown
    assert sorted(tag.name for tag in first.tags) == ['Konto', 'run-tag']
    with _db() as db:
        artifacts = db.scalars(select(JobArtifact).where(JobArtifact.job_id == first.id).order_by(JobArtifact.filename)).all()
        assert [(item.filename, item.kind, item.source_url) for item in artifacts] == [
            ('bild.png', 'image', f'{BASE}/files/img1'), ('handbuch.pdf', 'attachment', f'{BASE}/files/doc1'),
        ]
        states = db.scalars(select(ImportPageState).where(ImportPageState.source_id == env['source_id'])).all()
        assert sorted(state.page_id for state in states) == ['r1', 'r2', 'r3', 'r4', 'r5']
        assert next(state for state in states if state.page_id == 'r1').url == 'https://ui.example.com/items/r1'
        sync = db.get(ImportSync, env['sync_id'])
        assert sync.last_success_at is not None and sync.root_page_title == 'Wissensdatenbank'
        _snapshot, _digest, released = canonical_snapshot(db, db.get(Job, first.id), db.get(Collection, env['collection_id']))
    assert released['source_kind'] == 'api' and released['source_url'] == 'https://ui.example.com/items/r1'
    assert released['fetched_at'] == provenance['fetched_at']


def test_attachments_off_leaves_plain_labels(sent, server):
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['attachments']['enabled'] = False
    env = _setup(endpoint=endpoint, include_attachments=False)
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first = _page_jobs(env['run_id'])['r1']
    assert 'artifacts/' not in first.result_markdown and 'weave-artifact' not in first.result_markdown
    assert 'Handbuch' in first.result_markdown
    assert server.count('/files/') == 0


def test_enumeration_resumes_across_chunks(sent, server, monkeypatch):
    # A zero budget: every chunk reads exactly one list page, then continues.
    monkeypatch.setattr(import_tasks, '_api_enumeration_budget_seconds', lambda: 0.0)
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['api_enum']['cursor'] == {'offset': 2} and run.state['api_enum']['done'] is False
    assert [entry[0] for entry in run.state['frontier']] == ['r1', 'r2']
    assert run.state['api_items'] == {'r1': ['Erster Artikel', None], 'r2': ['Artikel 2', None]}
    assert run.state['discovery_complete'] is False and run.pages_imported == 0
    assert [name for name, *_ in sent] == ['import_confluence']
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5
    assert server.count('/items/') == 5
    assert sum(1 for _m, url, _h in server.calls if urlsplit(url).path == '/v1/items') == 3


def test_record_import_respects_chunk_budget(sent, server, monkeypatch):
    # API records run through the same page loop after the enumeration: an
    # exhausted chunk budget ends every chunk after one list page or one
    # record, and the run still completes.
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: 0.0)
    env = _setup()
    import_confluence(env['run_id'], 0)
    rounds = 0
    while sent:
        name, args, *_ = sent.pop(0)
        if name != 'import_confluence':
            continue
        before = _run(env['run_id']).pages_imported
        import_confluence(*args)
        rounds += 1
        assert rounds <= 20
        assert _run(env['run_id']).pages_imported - before <= 1
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5
    assert server.count('/items/') == 5
    # Three list pages, then one record per chunk (the first in the chunk
    # that finished the enumeration).
    assert rounds >= 6

def test_enumeration_and_record_loop_share_one_chunk_budget(sent, server, monkeypatch):
    # Each list page takes 4 s on a fake clock, the chunk budget is 10 s.
    # The enumeration (3 list pages for 5 records) ends at 12 s inside the
    # first chunk; the record loop must not start a fresh budget but import
    # one record and continue.
    from types import SimpleNamespace

    clock = {'now': 0.0}
    monkeypatch.setattr(import_tasks, 'time', SimpleNamespace(monotonic=lambda: clock['now']))
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: 10.0)
    original = api_source.safe_fetch

    def timed(url, **kwargs):
        if urlsplit(url).path == '/v1/items':
            clock['now'] += 4.0
        return original(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', timed)
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['discovery_complete'] is True
    assert run.pages_imported == 1
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5


def test_enumeration_budget_is_capped_by_the_chunk_budget(sent, server, monkeypatch):
    # The enumeration's own cap (600 s) is above the chunk budget (10 s):
    # with 6 s per list page it stops after the second page.
    from types import SimpleNamespace

    clock = {'now': 0.0}
    monkeypatch.setattr(import_tasks, 'time', SimpleNamespace(monotonic=lambda: clock['now']))
    monkeypatch.setattr(import_tasks, '_import_chunk_budget_seconds', lambda: 10.0)
    original = api_source.safe_fetch

    def timed(url, **kwargs):
        if urlsplit(url).path == '/v1/items':
            clock['now'] += 6.0
        return original(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', timed)
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['api_enum']['done'] is False
    assert run.state['api_enum']['cursor'] == {'offset': 4}
    assert run.pages_imported == 0

def test_soft_time_limit_during_enumeration_continues(sent, server, monkeypatch):
    calls = {'n': 0}
    original = server.__call__

    def flaky(url, **kwargs):
        if urlsplit(url).path == '/v1/items' and parse_qs(urlsplit(url).query).get('offset') == ['2'] and calls['n'] == 0:
            calls['n'] += 1
            raise SoftTimeLimitExceeded()
        return original(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', flaky)
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['api_enum']['cursor'] == {'offset': 2}
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5
    assert run.state['discovery_complete'] is True


def test_enumeration_errors_defer_or_fail(sent, server, monkeypatch):
    server.failures['/items'] = [SafeFetchError('connection reset', transient=True)]
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING and 'automatic retry' in run.error_message
    assert sent[-1][2].get('countdown') == 60
    _drain(sent)
    assert _run(env['run_id']).status == ImportRunStatus.FINISHED

    def not_json(url, **kwargs):
        if urlsplit(url).path == '/v1/items':
            return SafeFetchResponse(status_code=200, headers={'Content-Type': 'text/html'}, body=b'<html>', final_url=url)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', not_json)
    env = _setup()
    import_confluence(env['run_id'], 0)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FAILED and 'kein JSON' in run.error_message


def test_rejected_credentials_fail_the_run(sent, server):
    server.status['r1'] = 401
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FAILED and 'Anmeldung abgelehnt' in run.error_message
    assert run.pages_imported == 0


def test_skip_statuses_mark_records_unavailable_not_failed(sent, server):
    server.status['r3'] = 403
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 4 and run.pages_failed == 0
    # Skipped, not gone: only 404/410 mark a record unavailable.
    assert run.state['unavailable_pages'] == [] and run.state['visited']['r3'] is None
    assert run.state['errors'] == []


def test_refresh_fast_skip_and_force_reimport(sent, server):
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])
    assert len(first_jobs) == 5
    with _db() as db:
        state = db.scalar(select(ImportPageState).where(ImportPageState.source_id == env['source_id'], ImportPageState.page_id == 'r2'))
        assert state.page_version == api_source.ApiClient(base_url='https://x.invalid', endpoint=endpoint)._version('v1')

    # Unchanged list versions: no detail call at all, nothing new.
    server.calls.clear()
    server.records['r2']['v'] = 'v2'
    server.records['r2']['body'] = '<p>Neu</p>'
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.pages_imported == 1
    assert server.count('/items/') == 1  # only r2 changed
    assert run.state['visited']['r1'] == first_jobs['r1'].id
    changed = _page_jobs(refresh_id)['r2']
    assert changed.document_version == 2 and changed.previous_job_id == first_jobs['r2'].id
    assert 'Neu' in changed.result_markdown

    # An admin re-ingest (force_reimport) converts every unchanged record again.
    server.calls.clear()
    forced_id = _new_run(env, is_refresh=True, force_reimport=True)
    import_confluence(forced_id, 0)
    _drain(sent)
    run = _run(forced_id)
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5
    assert server.count('/items/') == 5
    forced = _page_jobs(forced_id)
    assert forced['r1'].document_version == 2 and forced['r3'].document_version == 2
    assert forced['r2'].document_version == 3
    assert forced['r1'].processing_info['settings']['import']['forced_reimport'] is True


def test_refresh_without_list_version_compares_the_content(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    server.records['r4']['body'] = '<p>Geändert</p>'
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 1
    assert sorted(_page_jobs(refresh_id)) == ['r4']


def test_missing_records_are_reported_only_after_a_complete_enumeration(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])
    removed = server.records.pop('r5')

    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED
    assert [entry['page_id'] for entry in run.state['missing_pages']] == ['r5']
    assert run.state['missing_pages'][0]['job_id'] == first_jobs['r5'].id

    # Still missing next time (the previous run's open finding carries over),
    # even though its own visited map no longer has r5.
    second_id = _new_run(env, is_refresh=True)
    import_confluence(second_id, 0)
    _drain(sent)
    assert [entry['page_id'] for entry in _run(second_id).state['missing_pages']] == ['r5']

    # A truncated enumeration reports nothing it merely did not reach.
    server.records['r5'] = removed
    server.records.pop('r1')
    capped = copy.deepcopy(env['options']['api'])
    capped['max_items'] = 2
    third_id = _new_run(env, is_refresh=True, api=capped)
    import_confluence(third_id, 0)
    _drain(sent)
    run = _run(third_id)
    assert run.state['api_enum']['truncated'] is True and run.state['discovery_complete'] is False
    assert run.state['missing_pages'] == []
    assert run.pages_discovered <= 2


def test_refresh_without_list_version_detects_title_and_tag_only_changes(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])

    unchanged_id = _new_run(env, is_refresh=True)
    import_confluence(unchanged_id, 0)
    _drain(sent)
    assert _run(unchanged_id).pages_imported == 0 and _page_jobs(unchanged_id) == {}

    server.records['r2']['title'] = 'Artikel 2 umbenannt'
    server.records['r3']['tags'] = ['Neu']
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 2
    changed = _page_jobs(refresh_id)
    assert sorted(changed) == ['r2', 'r3']
    for page_id in ('r2', 'r3'):
        assert changed[page_id].document_version == 2 and changed[page_id].previous_job_id == first_jobs[page_id].id
    assert _frontmatter(changed['r2'].result_markdown)['title'] == 'Artikel 2 umbenannt'
    assert [tag.name for tag in changed['r3'].tags if tag.name != 'run-tag'] == ['Neu']


def test_records_that_turn_unavailable_are_reported_missing_by_a_complete_refresh(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])

    server.status['r3'] = 403
    server.status['r4'] = 404
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED and run.state['discovery_complete'] is True
    # 404/410 say the record is gone; another skip status (403: e.g. a
    # permission problem) keeps the record's last import.
    assert run.state['unavailable_pages'] == ['r4']
    missing = {entry['page_id']: entry['job_id'] for entry in run.state['missing_pages']}
    assert missing == {'r4': first_jobs['r4'].id}
    with _db() as db:
        kept = db.scalar(select(ImportPageState).where(ImportPageState.source_id == env['source_id'], ImportPageState.page_id == 'r3'))
        assert kept.job_id == first_jobs['r3'].id


def test_missing_baseline_survives_truncated_and_non_refresh_runs(sent, server):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    server.records.pop('r5')

    capped = copy.deepcopy(env['options']['api'])
    capped['max_items'] = 3
    truncated_id = _new_run(env, is_refresh=True, api=capped)
    import_confluence(truncated_id, 0)
    _drain(sent)
    run = _run(truncated_id)
    assert run.state['api_enum']['truncated'] is True and run.state['missing_pages'] == []

    manual_id = _new_run(env)  # not a refresh: reports nothing, keeps the baseline
    import_confluence(manual_id, 0)
    _drain(sent)
    assert _run(manual_id).state['missing_pages'] == []

    full_id = _new_run(env, is_refresh=True)
    import_confluence(full_id, 0)
    _drain(sent)
    assert [entry['page_id'] for entry in _run(full_id).state['missing_pages']] == ['r5']


def test_interrupted_attachment_phase_never_commits_placeholder_links(sent, server):
    server.failures['/files/doc1'] = [SoftTimeLimitExceeded()]
    env = _setup()
    import_confluence(env['run_id'], 0)
    # The chunk stopped inside r1's attachment phase, after a heartbeat commit.
    first = _page_jobs(env['run_id'])['r1']
    assert 'weave-artifact.invalid' not in first.result_markdown
    assert 'Handbuch' in first.result_markdown
    _drain(sent)
    assert _run(env['run_id']).status == ImportRunStatus.FINISHED
    assert 'weave-artifact.invalid' not in _page_jobs(env['run_id'])['r1'].result_markdown


def test_attachment_children_carry_the_parent_provenance(sent, server):
    env = _setup(ocr_attachments=True)
    import_confluence(env['run_id'], 0)
    others = _drain(sent)
    children = [job for job in _jobs(env['run_id']) if job.processing_info['settings']['mode'] == 'import_attachment']
    assert [job.original_filename for job in children] == ['handbuch.pdf']
    child_import = children[0].processing_info['settings']['import']
    assert child_import['source_kind'] == 'api'
    assert child_import['source_url'] == 'https://ui.example.com/items/r1'
    assert child_import['fetched_at'].endswith('Z')
    # enqueued after the page commit (plus the finalize backstop re-send)
    assert {name for name, _args in others} == {'process_job'}
    assert {args[0] for _name, args in others} == {children[0].id}


def test_child_provenance_helper_covers_every_kind():
    def job(import_info):
        return Job(processing_info={'settings': {'import': import_info}})

    assert import_tasks._child_provenance(job({'source_url': 'https://wiki/x', 'source_page_id': '1'})) == {'source_url': 'https://wiki/x'}
    assert import_tasks._child_provenance(job({'source_kind': 'website', 'source_url': 'https://h/p', 'fetched_at': '2026-01-01T00:00:00Z'})) == {
        'source_kind': 'website', 'source_url': 'https://h/p', 'fetched_at': '2026-01-01T00:00:00Z',
    }
    assert import_tasks._child_provenance(job({'source_kind': 'api', 'source_url': ''})) == {'source_kind': 'api'}


def test_api_syncs_have_a_higher_refresh_floor(sent, server):
    env = _setup()
    now = datetime.now(timezone.utc)
    with _db() as db:
        sync = db.get(ImportSync, env['sync_id'])
        sync.enabled = True
        sync.interval_seconds = 900
        sync.last_success_at = now - timedelta(seconds=2000)
        db.commit()
        db.refresh(sync)
        assert refresh_tasks.effective_interval_seconds(sync) == settings.import_api_min_interval_seconds
        assert refresh_tasks._is_due(sync, now) is False
        sync.last_success_at = now - timedelta(seconds=settings.import_api_min_interval_seconds + 1)
        assert refresh_tasks._is_due(sync, now) is True
        source = db.get(ImportSource, env['source_id'])
        source.kind = 'website'
        sync.last_success_at = now - timedelta(seconds=2000)
        assert refresh_tasks.effective_interval_seconds(sync) == 900
        db.rollback()


def test_soft_time_limit_after_the_frontier_append_resumes_from_the_last_commit(sent, server, monkeypatch):
    """Regression: the limit hits between a page's frontier append and its
    api_enum assignment (here: while recording the page's last id). The
    continuation must re-read that page instead of ending the enumeration
    (r5 on the next page would never be imported)."""
    original_init = import_tasks._RunState.__init__
    fired = {'done': False}

    class LimitOnR4(dict):
        def __setitem__(self, key, value):
            if key == 'r4' and not fired['done']:
                fired['done'] = True
                raise SoftTimeLimitExceeded()
            super().__setitem__(key, value)

    def init(self, run):
        original_init(self, run)
        self.api_items = LimitOnR4(self.api_items)

    monkeypatch.setattr(import_tasks._RunState, '__init__', init)
    env = _setup()
    import_confluence(env['run_id'], 0)
    assert fired['done']
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.RUNNING
    assert run.state['api_enum']['cursor'] == {'offset': 2} and run.state['api_enum']['done'] is False
    assert [entry[0] for entry in run.state['frontier']] == ['r1', 'r2']
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5 and run.pages_discovered == 5
    assert run.state['discovery_complete'] is True


def test_a_changed_mapping_reimports_records_with_a_list_version(sent, server):
    """Regression: with list.version_path the stored version must still
    move when the sync's mapping changes (PATCH /syncs), or the new mapping
    would never reach already imported records."""
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    import_confluence(env['run_id'], 0)
    _drain(sent)

    unchanged_id = _new_run(env, is_refresh=True)
    import_confluence(unchanged_id, 0)
    _drain(sent)
    assert _run(unchanged_id).pages_imported == 0

    remapped = copy.deepcopy(endpoint)
    remapped['metadata'] = [{'key': 'language', 'path': 'lang'}, {'key': 'headline', 'path': 'title'}]
    remapped_id = _new_run(env, is_refresh=True, api=remapped)
    import_confluence(remapped_id, 0)
    _drain(sent)
    run = _run(remapped_id)
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 5
    assert _frontmatter(_page_jobs(remapped_id)['r2'].result_markdown)['headline'] == 'Artikel 2'


def _lookup_endpoint():
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['attachments']['lookup'] = {'ids_path': 'id', 'request': {'path': '/rel/{id}'}, 'items_path': 'files[*]'}
    return endpoint


def _with_lookup(server, monkeypatch, failing: dict):
    def fetch(url, **kwargs):
        path = urlsplit(url).path[len('/v1'):]
        if path == '/rel/r1':
            server.calls.append((kwargs.get('method', 'GET'), url, dict(kwargs.get('headers') or {})))
            if failing['on']:
                return server._json({}, url, status=500)
            return server._json({'files': [{'id': 'doc2', 'name': 'extra.pdf'}]}, url)
        if path.startswith('/rel/'):
            return server._json({'files': []}, url)
        if path == '/files/doc2':
            return SafeFetchResponse(status_code=200, headers={'Content-Type': 'application/pdf'}, body=PDF, final_url=url)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', fetch)


def _artifact_names(job_id):
    with _db() as db:
        return sorted(db.scalars(select(JobArtifact.filename).where(JobArtifact.job_id == job_id)))


def test_a_failed_attachment_lookup_never_creates_a_version_without_files(sent, server, monkeypatch):
    """Regression: a passing lookup failure shortened the attachment list,
    which changed the signature and re-imported an unchanged record without
    the lookup's files."""
    failing = {'on': False}
    _with_lookup(server, monkeypatch, failing)
    env = _setup(endpoint=_lookup_endpoint())
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first = _page_jobs(env['run_id'])['r1']
    assert _artifact_names(first.id) == ['bild.png', 'extra.pdf', 'handbuch.pdf']

    # Unchanged record, failing lookup: still unchanged (no new version).
    failing['on'] = True
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED and run.pages_imported == 0

    # Changed record, failing lookup: imported with the files still found,
    # an error, and no signature ...
    server.records['r1']['body'] += '<p>Neu</p>'
    changed_id = _new_run(env, is_refresh=True)
    import_confluence(changed_id, 0)
    _drain(sent)
    run = _run(changed_id)
    assert run.pages_imported == 1
    assert any('attachment listing incomplete' in error['error'] for error in run.state['errors'])
    changed = _page_jobs(changed_id)['r1']
    assert _artifact_names(changed.id) == ['bild.png', 'handbuch.pdf']
    assert 'attachments_signature' not in changed.processing_info['settings']['import']

    # ... so the next refresh with a working lookup adds the missing file.
    failing['on'] = False
    healed_id = _new_run(env, is_refresh=True)
    import_confluence(healed_id, 0)
    _drain(sent)
    run = _run(healed_id)
    assert run.pages_imported == 1
    healed = _page_jobs(healed_id)['r1']
    assert _artifact_names(healed.id) == ['bild.png', 'extra.pdf', 'handbuch.pdf']
    assert healed.processing_info['settings']['import']['attachments_signature']


def _second_api_sync(env, endpoint, scope_value):
    """Another API import (sync) of the same connection into the same space."""
    run_id = _new_run(env, api=endpoint)
    with _db() as db:
        run = db.get(ImportRun, run_id)
        sync = ImportSync(
            source_id=run.source_id, owner_id=run.owner_id, scope_type='api', scope_value=scope_value,
            collection_id=env['collection_id'], options=run.options,
        )
        db.add(sync)
        db.flush()
        run.scope_value, run.sync_id = scope_value, sync.id
        db.commit()
    return run_id


def test_records_still_delivered_by_another_api_import_are_not_missing(sent, server, monkeypatch):
    """Regression: page state is shared per (connection, space, record id);
    a record that left import A's list but import B still lists must not be
    reported missing by A (its withdrawal would remove B's document)."""
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    other = copy.deepcopy(ENDPOINT)
    other['list']['request']['query'] = {'category': 'b'}
    listed_by_a = {'r2', 'r3', 'r4'}

    def fetch(url, **kwargs):
        parts = urlsplit(url)
        if parts.path == '/v1/items':
            only = {'r1'} if 'category' in parse_qs(parts.query) else listed_by_a
            ids = [rid for rid in server.records if rid in only]
            return server._json({'total': len(ids), 'items': [{'id': rid, 'title': server.records[rid]['title'], 'v': 'v1'} for rid in ids]}, url)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', fetch)
    other_id = _second_api_sync(env, other, 'GET /items #bbbbbbbbbbbb')
    import_confluence(other_id, 0)
    _drain(sent)
    assert _run(other_id).status == ImportRunStatus.FINISHED

    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.state['discovery_complete'] is True
    assert sorted(entry['page_id'] for entry in run.state['missing_pages']) == ['r5']
    with _db() as db:
        assert import_tasks.ids_delivered_elsewhere(db, db.get(ImportRun, refresh_id), {'r1', 'r5'}) == {'r1'}


def test_a_file_whose_reported_size_changed_is_compared(sent, server, monkeypatch):
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['attachments']['size_path'] = 'size'
    endpoint['updated_path'] = 'updated'
    env = _setup(endpoint=endpoint)
    record = server.records['r1']
    record['updated'] = '2024-01-01'
    record['files'][1]['size'] = 10
    content = {'pdf': PDF}

    def fetch(url, **kwargs):
        response = server(url, **kwargs)
        if urlsplit(url).path.endswith('/files/doc1'):
            response.body = content['pdf']
        return response

    monkeypatch.setattr(api_source, 'safe_fetch', fetch)

    def refresh() -> ImportRun:
        run_id = _new_run(env, is_refresh=True)
        import_confluence(run_id, 0)
        _drain(sent)
        return _run(run_id)

    import_confluence(env['run_id'], 0)
    _drain(sent)
    downloads = server.count('/files/doc1')
    assert refresh().pages_imported == 0
    assert server.count('/files/doc1') == downloads

    record['files'][1]['size'] = 11
    assert refresh().pages_imported == 0
    assert refresh().pages_imported == 0
    assert server.count('/files/doc1') == downloads + 1

    record['files'][1]['size'] = 12
    content['pdf'] = PDF + b' new'
    assert refresh().pages_imported == 1
    assert refresh().pages_imported == 0


def test_a_repeated_list_page_never_reports_existing_records_missing(sent, server, monkeypatch):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)

    def fetch(url, **kwargs):
        if urlsplit(url).path == '/v1/items':
            return server._json({'total': 5, 'items': [{'id': 'r1', 'v': 'v1'}, {'id': 'r2', 'v': 'v1'}]}, url)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', fetch)
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.state['api_enum']['truncated'] is True and run.state['discovery_complete'] is False
    assert run.state['missing_pages'] == []


@pytest.mark.parametrize('list_version', [False, True])
def test_a_transient_download_failure_is_fetched_again_by_the_next_refresh(sent, server, list_version):
    """Regression: the signature was recorded before the downloads, so a
    file lost to a passing error was never fetched again."""
    endpoint = copy.deepcopy(ENDPOINT)
    if list_version:
        endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    server.failures['/files/doc1'] = [SafeFetchError('temporary error', transient=True)]
    import_confluence(env['run_id'], 0)
    _drain(sent)
    job = _page_jobs(env['run_id'])['r1']
    assert _artifact_names(job.id) == ['bild.png']
    assert job.processing_info['settings']['import']['attachments_retry'] == ['doc1']

    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.pages_imported == 1 and sorted(_page_jobs(refresh_id)) == ['r1']
    healed = _page_jobs(refresh_id)['r1']
    assert _artifact_names(healed.id) == ['bild.png', 'handbuch.pdf']
    assert healed.processing_info['settings']['import']['attachments_signature']
    assert 'attachments_retry' not in healed.processing_info['settings']['import']


@pytest.mark.parametrize('list_version', [False, True])
def test_an_attachment_that_keeps_failing_is_retried_a_bounded_number_of_times(sent, server, list_version):
    """Regression: an attachment failing transiently on every attempt kept
    the signature unset, so every refresh of the unchanged record created a
    new version (and re-downloaded every file)."""
    endpoint = copy.deepcopy(ENDPOINT)
    if list_version:
        endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    server.failures['/files/doc1'] = [SafeFetchError('temporary error', transient=True) for _ in range(10)]
    import_confluence(env['run_id'], 0)
    _drain(sent)
    jobs = [_page_jobs(env['run_id'])['r1']]
    for _ in range(4):
        refresh_id = _new_run(env, is_refresh=True)
        import_confluence(refresh_id, 0)
        _drain(sent)
        assert _run(refresh_id).status == ImportRunStatus.FINISHED
        jobs.extend(_page_jobs(refresh_id).values())
    # The first import plus two retries; then the unchanged record stays.
    assert [job.document_version for job in jobs] == [1, 2, 3]
    assert server.count('/files/doc1') == 3
    import_info = jobs[-1].processing_info['settings']['import']
    assert import_info['attachments_retry'] == ['doc1'] and import_info['attachments_retry_attempts'] == 3

    # A changed attachment listing is a change again (with a list version,
    # only a new record version is -- the fast skip trusts it).
    server.failures['/files/doc1'] = []
    server.records['r1']['files'].append({'id': 'img2', 'name': 'zwei', 'mime': 'image/png'})
    if list_version:
        server.records['r1']['v'] = 'v2'
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    assert _run(refresh_id).pages_imported == 1
    assert _artifact_names(_page_jobs(refresh_id)['r1'].id) == ['bild.png', 'handbuch.pdf']


def test_a_permanent_download_failure_keeps_the_signature(sent, server):
    env = _setup()
    server.failures['/files/doc1'] = [SafeFetchError('blocked', transient=False)]
    import_confluence(env['run_id'], 0)
    _drain(sent)
    job = _page_jobs(env['run_id'])['r1']
    assert _artifact_names(job.id) == ['bild.png']
    assert job.processing_info['settings']['import']['attachments_signature']
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    assert _run(refresh_id).pages_imported == 0


def _with_unsupported_file(server, monkeypatch):
    """r1 gains an attachment of an unsupported type: downloaded, then
    deliberately skipped (never stored as an artifact)."""
    server.records['r1']['files'].append({'id': 'exe1', 'name': 'tool.exe'})

    def fetch(url, **kwargs):
        if urlsplit(url).path == '/v1/files/exe1':
            server.calls.append((kwargs.get('method', 'GET'), url, dict(kwargs.get('headers') or {})))
            return SafeFetchResponse(status_code=200, headers={'Content-Type': 'application/octet-stream'}, body=b'MZ\x90\x00', final_url=url)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', fetch)


@pytest.mark.parametrize('list_version', [False, True])
def test_a_deliberately_skipped_attachment_never_causes_a_spurious_version_after_a_retry(sent, server, monkeypatch, list_version):
    """Regression: after a transient download failure the refresh check fell
    back to "is every listed attachment stored", which a deliberately skipped
    file (unsupported type, size cap) never is."""
    _with_unsupported_file(server, monkeypatch)
    endpoint = copy.deepcopy(ENDPOINT)
    if list_version:
        endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    server.failures['/files/doc1'] = [SafeFetchError('temporary error', transient=True)]
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first = _page_jobs(env['run_id'])['r1']
    assert _artifact_names(first.id) == ['bild.png']

    assert first.processing_info['settings']['import']['attachments_retry'] == ['doc1']

    # The failed file is fetched again (as the next version) ...
    retry_id = _new_run(env, is_refresh=True)
    import_confluence(retry_id, 0)
    _drain(sent)
    assert _run(retry_id).pages_imported == 1
    healed = _page_jobs(retry_id)['r1']
    assert healed.document_version == 2 and _artifact_names(healed.id) == ['bild.png', 'handbuch.pdf']

    # ... and an unchanged record stays unchanged afterwards, although the
    # unsupported file is still listed and still not stored.
    unchanged_id = _new_run(env, is_refresh=True)
    import_confluence(unchanged_id, 0)
    _drain(sent)
    assert _run(unchanged_id).pages_imported == 0 and _page_jobs(unchanged_id) == {}


def test_a_run_that_could_read_no_record_reports_nothing_missing(sent, server):
    """Regression: a key that lost its read permission answers 403 (or 404)
    for every record; the run reported the whole knowledge base missing."""
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])

    removed = server.records.pop('r5')
    for rid in ('r1', 'r2', 'r3'):
        server.status[rid] = 403
    server.status['r4'] = 404
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED and run.state['discovery_complete'] is True
    assert run.state['missing_pages'] == []
    assert run.state['api_detail_ok'] == 0 and run.state['api_detail_skipped'] == 4
    assert any('Kein Datensatz konnte gelesen werden' in error['error'] for error in run.state['errors'])
    # The unconfirmed record is carried forward, not dropped ...
    assert run.state['missing_baseline'] == ['r5']

    # ... so once the records are readable again, a refresh reports what is
    # really gone.
    server.status.clear()
    healed_id = _new_run(env, is_refresh=True)
    import_confluence(healed_id, 0)
    _drain(sent)
    run = _run(healed_id)
    assert run.state['api_detail_ok'] > 0
    missing = {entry['page_id']: entry['job_id'] for entry in run.state['missing_pages']}
    assert missing == {'r5': first_jobs['r5'].id}
    assert removed and not any('Kein Datensatz konnte gelesen werden' in error['error'] for error in run.state['errors'])


def test_a_fast_skipped_refresh_still_reports_a_changed_record_that_is_gone(sent, server):
    """Regression: with a list version, the unchanged records are confirmed
    without a detail call; a single changed record answering 404 made the run
    look unreadable, so it was never reported missing."""
    endpoint = copy.deepcopy(ENDPOINT)
    endpoint['list']['version_path'] = 'v'
    env = _setup(endpoint=endpoint)
    import_confluence(env['run_id'], 0)
    _drain(sent)
    first_jobs = _page_jobs(env['run_id'])

    server.records['r2']['v'] = 'v2'
    server.status['r2'] = 404
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FINISHED
    assert run.state['api_detail_ok'] == 4 and run.state['api_detail_skipped'] == 1
    missing = {entry['page_id']: entry['job_id'] for entry in run.state['missing_pages']}
    assert missing == {'r2': first_jobs['r2'].id}
    assert not any('Kein Datensatz konnte gelesen werden' in error['error'] for error in run.state['errors'])


def test_rejected_credentials_in_the_attachment_phase_fail_the_run(sent, server, monkeypatch):
    """Regression: an ApiAuthError while downloading attachments was
    recorded as an attachment error and the run went on."""
    def unauthorized(url, **kwargs):
        if urlsplit(url).path == '/v1/files/doc1':
            server.calls.append((kwargs.get('method', 'GET'), url, dict(kwargs.get('headers') or {})))
            return server._json({}, url, status=401)
        return server(url, **kwargs)

    monkeypatch.setattr(api_source, 'safe_fetch', unauthorized)
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FAILED and 'Anmeldung abgelehnt' in run.error_message
    assert not any('download failed' in error['error'] for error in run.state['errors'])
    # Nothing after r1 was read; r1 itself is not visited unless its job row
    # was committed (a heartbeat inside the attachment phase).
    assert server.count('/items/r2') == 0
    with _db() as db:
        for page_id, job_id in run.state['visited'].items():
            assert job_id is None or db.get(Job, job_id) is not None


def test_rejected_credentials_in_the_refresh_attachment_check_fail_the_run(sent, server, monkeypatch):
    env = _setup()
    import_confluence(env['run_id'], 0)
    _drain(sent)

    def raise_auth(self, page_id):
        raise api_source.ApiAuthError('Anmeldung abgelehnt (HTTP 401)', status_code=401)

    monkeypatch.setattr(api_source.ApiClient, 'iter_attachments', raise_auth)
    refresh_id = _new_run(env, is_refresh=True)
    import_confluence(refresh_id, 0)
    _drain(sent)
    run = _run(refresh_id)
    assert run.status == ImportRunStatus.FAILED and 'Anmeldung abgelehnt' in run.error_message
    assert run.pages_imported == 0


def test_an_api_run_conflicting_with_another_import_of_its_space_fails(sent, server):
    """The worker side of the record-identity rule (import_routes refuses
    to save such a sync): a scheduled run of a sync saved before the check."""
    env = _setup()
    other = copy.deepcopy(ENDPOINT)
    other['list']['request']['query'] = {'category': 'b'}
    other['detail']['request']['path'] = '/faq/{id}'
    with _db() as db:
        db.add(ImportSync(
            source_id=env['source_id'], owner_id=env['owner'].id, scope_type='api', scope_value='GET /items #bbbbbbbbbbbb',
            collection_id=env['collection_id'], options={**env['options'], 'api': other},
        ))
        db.commit()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FAILED and 'Datensatz-IDs' in run.error_message
    assert server.calls == []
    with _db() as db:
        assert db.get(ImportSync, env['sync_id']).last_error
    # Same detail request and mapping, another list: no conflict.
    with _db() as db:
        conflict = import_tasks.conflicting_api_sync(
            db, source_id=env['source_id'], collection_id=env['collection_id'], scope_value='GET /items #000000000000',
            options={'api': {**ENDPOINT, 'list': {**ENDPOINT['list'], 'request': {'method': 'GET', 'path': '/items', 'query': {'x': '1'}}}}},
        )
        assert conflict is not None  # the /faq import above still differs
        assert import_tasks.api_record_identity(ENDPOINT) == import_tasks.api_record_identity(
            {**ENDPOINT, 'list': {**ENDPOINT['list'], 'request': {'method': 'GET', 'path': '/other'}}}
        )
        assert import_tasks.api_record_identity(ENDPOINT) != import_tasks.api_record_identity(other)


def test_the_attachment_settings_are_part_of_the_record_identity(sent, server):
    """Regression: two imports of one space that differed only in their
    attachment settings (or the include_attachments option) were allowed
    and re-versioned the shared records back and forth on every refresh."""
    env = _setup()
    no_files = copy.deepcopy(ENDPOINT)
    no_files['attachments']['enabled'] = False
    assert import_tasks.api_record_identity(ENDPOINT) != import_tasks.api_record_identity(no_files)
    assert import_tasks.api_record_identity(ENDPOINT, include_attachments=False) == import_tasks.api_record_identity(no_files)
    other_download = copy.deepcopy(ENDPOINT)
    other_download['attachments']['download'] = {'method': 'GET', 'path': '/blobs/{id}'}
    assert import_tasks.api_record_identity(ENDPOINT) != import_tasks.api_record_identity(other_download)

    other = copy.deepcopy(ENDPOINT)
    other['list']['request']['query'] = {'category': 'b'}
    with _db() as db:
        db.add(ImportSync(
            source_id=env['source_id'], owner_id=env['owner'].id, scope_type='api', scope_value='GET /items #bbbbbbbbbbbb',
            collection_id=env['collection_id'], options={**env['options'], 'api': other, 'include_attachments': False},
        ))
        db.commit()
    import_confluence(env['run_id'], 0)
    _drain(sent)
    run = _run(env['run_id'])
    assert run.status == ImportRunStatus.FAILED and 'Anhang-Einstellung' in run.error_message
